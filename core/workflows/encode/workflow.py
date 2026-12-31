"""
core/workflows/encode/workflow.py — FFmpeg encode workflow with optional HDR metadata injection.

Public:
    EncodeWorkflow
"""

from __future__ import annotations

import dataclasses
import functools
import json
import math
import os
import random
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable, Sequence
from uuid import uuid4

from PySide6.QtCore import QObject, Qt, Signal
from core.bluray import append_ffmpeg_input_args, ffprobe_input_args
from core.fel.hdr10plus import engine_image_label
from core.workflows.common.audio_timestamps import (
    adjust_input_seek, adjust_input_timestamp, input_seeks, offset_seek_corrections, preroll_input_offset,
    probe_timestamp_payload, timestamp_seconds,
)
from core.raw_video import raw_frame_rate
from core.runner import CommandError, TaskCancelledError, TaskSignals, ToolRunner
from core.subprocess_utils import (
    run_cancellable_capture,
    subprocess_text_kwargs,
)
from core.subtitle_codec import plan_subtitle_codec
from core.version import APP_VERSION_LABEL
from core.workdir import (
    FailedWorkDirRetention,
    RetainedProcessWorkDir,
    download_tmdb_cover,
    prepare_process_work_dir,
    process_dir_payload_bytes,
    relocate_tmdb_covers_to_process_dir,
    remove_path,
)
from core.workflows.remux import write_mediainfo_nfo
from core.workflows.remux_plan import MATROSKA_EXTENSIONS
from core.workflows.common.remux_postprocess import RemuxPostprocessService
from core.workflows.common.ffmpeg_runtime import (
    default_ffmpeg_thread_count as _default_ffmpeg_thread_count,
    ffmpeg_progress_args as _common_ffmpeg_progress_args,
    ffmpeg_thread_args as _common_ffmpeg_thread_args,
    normalize_ffmpeg_thread_count as _normalize_ffmpeg_thread_count,
    normalize_max_parallel_video_encodes as _normalize_max_parallel_video_encodes,
    normalize_x265_frame_threads as _normalize_x265_frame_threads,
)
from core.workflows.common.metadata import (
    matroska_video_tag_args as _matroska_video_tag_args,
    resolve_global_tags as _common_resolve_global_tags,
)
from core.workflows.common.sync_rewrite import (
    REWRITE_SUBTITLE_CODECS,
    SYNC_REWRITE_MODE_OFFSET,
    SyncRewriteService,
    normalized_rewrite_codec,
    normalized_sync_rewrite_mode,
    sync_rewrite_output_token,
)
from core.workflows.common.track_statistics import derive_output_statistics
from core.workflows.encode.catalog import (
    is_h264_video_codec,
    is_nvenc_hevc as _is_nvenc_hevc,
    supports_dovi,
    supports_hdr_output,
)
from core.workflows.encode.domain import (
    uses_two_pass_video as _uses_two_pass_video_domain,
    EncodeCodecDomainCallbacks as _EncodeCodecDomainCallbacks,
    needs_static_hdr_sei_reinjection as _needs_static_hdr_sei_reinjection_domain,
)
from core.workflows.encode import runtime_helpers as _runtime_helpers
from core.workflows.encode.runtime_helpers import (
    EncodeOffsetInputSpec as _EncodeOffsetInputSpec,
    VideoPreparationResourcePolicy as _VideoPreparationResourcePolicy,
    VideoTrackPrepSpec as _VideoTrackPrepSpec,
    ui_encode_progress_message as _ui_encode_progress_message,
)

from core.workflows.encode.runtime import ram_buffer as _ram_buffer_module
from core.workflows.encode.runtime import (
    AttachmentPreparationService as _AttachmentPreparationService,
    AttachmentPreparationServiceCallbacks as _AttachmentPreparationServiceCallbacks,
    DirectOutputRunner as _DirectOutputRunner,
    DirectOutputRunnerCallbacks as _DirectOutputRunnerCallbacks,
    MetadataInjectRunner as _MetadataInjectRunner,
    MetadataInjectRunnerCallbacks as _MetadataInjectRunnerCallbacks,
    MultiVideoPipelineRunner as _MultiVideoPipelineRunner,
    MultiVideoPipelineRunnerCallbacks as _MultiVideoPipelineRunnerCallbacks,
    SignalBindingService as _SignalBindingService,
    SignalBindingServiceCallbacks as _SignalBindingServiceCallbacks,
    StaticHdrEstimateService as _StaticHdrEstimateService,
    default_attachment_filename as _default_attachment_filename,
    extract_attachment_data as _extract_attachment_data_runtime,
    extract_attached_pic as _extract_attached_pic_runtime,
    format_bytes as _format_bytes_runtime,
    probe_attachment_stream as _probe_attachment_stream_runtime,
    unique_attachment_path as _unique_attachment_path_runtime,
)
from core.workflows.encode.runtime.dynamic_hdr import (
    DynamicHdrConfigNormalizer,
    DynamicHdrNormalizerCallbacks,
)
from core.workflows.encode.runtime.hdr_metadata import HdrMetadataProbeService
from core.pipeline_command import PipelineCommand as _PipelineCommand
from core.pipeline_command import command_preview_tokens as _command_preview_tokens
from core.workflows.encode.engine_memory import TrtShortage, trt_shortage as _trt_memory_shortage
from core.workflows.encode.interpolation import (
    INTERPOLATION_FACTORS as _INTERPOLATION_FACTORS,
    INTERPOLATION_MODELS as _INTERPOLATION_MODELS,
    INTERPOLATION_MODES as _INTERPOLATION_MODES,
    INTERPOLATION_TTA_LEVELS as _INTERPOLATION_TTA_LEVELS,
    compatible_preset as _compatible_preset,
    engine_gpu_memory as _engine_gpu_memory,
    model_fallback_warning as _model_fallback_warning,
    rife_capabilities as _rife_capabilities,
    rife_support_errors as _rife_support_errors,
    rife_supports as _rife_supports,
    restore_support_errors as _restore_support_errors,
    InterpolationSource as _InterpolationSource,
    build_rife_stage as _build_rife_stage,
    decode_normalization_rate as _decode_normalization_rate,
    engine_filter_args as _engine_filter_args,
    enhance_support_errors as _enhance_support_errors,
    rebuilds_faces as _rebuilds_faces,
    sharpen_support_errors as _sharpen_support_errors,
    RESTORE_DECODE_FORMAT as _RESTORE_DECODE_FORMAT,
    parse_rife_progress as _parse_rife_progress,
    interpolation_source_from_probe as _interpolation_source_from_probe,
    stream_start_time as _stream_start_time,
)
from core.workflows.encode.runtime.metadata_inject import (
    _build_dovi_record_from_rpu as _build_dovi_record_from_rpu_runtime,
)
from core.workflows.encode.runtime.mux_assembly import (
    EncodeFinalMuxBuilder as _EncodeFinalMuxBuilder,
    EncodeFinalMuxBuilderCallbacks as _EncodeFinalMuxBuilderCallbacks,
    EncodeStreamMappingCallbacks as _EncodeStreamMappingCallbacks,
    EncodeStreamMappingService as _EncodeStreamMappingService,
    TrackMetadataArgsBuilder as _TrackMetadataArgsBuilder,
    TrackMetadataArgsBuilderCallbacks as _TrackMetadataArgsBuilderCallbacks,
    disposition_value_from_edit as _disposition_value_from_edit_runtime,
    normalized_track_language_value as _normalized_track_language_value_runtime,
    track_spec_for_track_order as _track_spec_for_track_order_runtime,
)
from core.workflows.encode.runtime.multisource_sync import (
    EncodeMultisourceSyncCallbacks as _EncodeMultisourceSyncCallbacks,
    EncodeMultisourceSyncService as _EncodeMultisourceSyncService,
    append_offset_aux_inputs as _append_offset_aux_inputs_runtime,
    append_strict_interleave_mux_flags as _append_strict_interleave_mux_flags_runtime,
)
from core.workflows.encode.runtime.nvencc import (
    build_nvencc_command as _build_nvencc_command_runtime,
    is_nvencc_codec as _is_nvencc_codec_runtime,
    nvencc_requires_ffmpeg_filter_pipe as _nvencc_requires_ffmpeg_filter_pipe,
    nvencc_supports_dynamic_hdr as _nvencc_supports_dynamic_hdr_runtime,
)
from core.workflows.encode.runtime.nvencc_execution import (
    NvenccDirectOutputRunner as _NvenccDirectOutputRunner,
    NvenccDirectOutputRunnerCallbacks as _NvenccDirectOutputRunnerCallbacks,
    NvenccPipeExecutor as _NvenccPipeExecutor,
    NvenccRuntimeRemuxBuilder as _NvenccRuntimeRemuxBuilder,
    NvenccRuntimeRemuxBuilderCallbacks as _NvenccRuntimeRemuxBuilderCallbacks,
    build_nvencc_pipeline_commands as _build_nvencc_pipeline_commands_runtime,
    nvencc_needs_ffmpeg_pipe as _nvencc_needs_ffmpeg_pipe,
)
from core.workflows.encode.mux_backend import (
    EncodeMuxDecision as _EncodeMuxDecision,
    PIPELINE_FFMPEG_DIRECT as _PIPELINE_FFMPEG_DIRECT,
    PIPELINE_METADATA_INJECT as _PIPELINE_METADATA_INJECT,
    PIPELINE_MULTI_VIDEO as _PIPELINE_MULTI_VIDEO,
    PIPELINE_NVENCC_DIRECT as _PIPELINE_NVENCC_DIRECT,
    select_encode_mux_backend as _select_encode_mux_backend,
)
from core.workflows.encode.runtime.native_mux import (
    NativeVideoArtifactRef as _NativeVideoArtifactRef,
    assemble_encode_output_native as _assemble_encode_output_native,
    audio_rewrite_is_final,
    audio_rewrite_request,
)
from core.workflows.encode.runtime.nvencc_routing import (
    NvenccInputRouter as _NvenccInputRouter,
    NvenccInputRouting as _NvenccInputRouting,
    NvenccRoutingCallbacks as _NvenccRoutingCallbacks,
    fps_expr_to_float as _fps_expr_to_float_runtime,
    mediainfo_video_fps_expr as _mediainfo_video_fps_expr_runtime,
    mediainfo_video_is_vfr as _mediainfo_video_is_vfr_runtime,
    normalize_frame_rate_expr as _normalize_frame_rate_expr_runtime,
    nvencc_can_use_native_timestamps as _nvencc_can_use_native_timestamps_runtime,
    nvencc_crop_offsets_from_extra_params as _nvencc_crop_offsets_from_extra_params_runtime,
    nvencc_dovi_rpu_prm as _nvencc_dovi_rpu_prm_runtime,
    nvencc_raw_input_needs_fps_hint as _nvencc_raw_input_needs_fps_hint_runtime,
    source_is_vfr as _source_is_vfr_runtime,
    source_video_dimensions as _source_video_dimensions_runtime,
    source_video_fps_expr as _source_video_fps_expr_runtime,
)
from core.workflows.encode.runtime.preparation import (
    EncodePreparationRunner as _EncodePreparationRunner,
    EncodePreparationRunnerCallbacks as _EncodePreparationRunnerCallbacks,
)
from core.workflows.encode.runtime.video_preparation import (
    TwoPassLogCleanupService as _TwoPassLogCleanupService,
    TwoPassRunner as _TwoPassRunner,
    TwoPassRunnerCallbacks as _TwoPassRunnerCallbacks,
    VideoOnlyCommandBuilder as _VideoOnlyCommandBuilder,
    VideoOnlyCommandBuilderCallbacks as _VideoOnlyCommandBuilderCallbacks,
    VideoPreparationPolicyCallbacks as _VideoPreparationPolicyCallbacks,
    VideoPreparationPolicyService as _VideoPreparationPolicyService,
)
from core.workflows.encode.backends import (
    BackendContext as _BackendContext,
    ProgressEvent as _ProgressEvent,
    backend_for_codec as _backend_for_codec_runtime,
)
from core.workflows.encode.runtime.command_builders import (
    EncodeCommandBuilderCallbacks as _EncodeCommandBuilderCallbacks,
    build_runtime_single_pass_with_sync as _build_runtime_single_pass_with_sync_runtime,
    build_runtime_two_pass_with_sync as _build_runtime_two_pass_with_sync_runtime,
    build_single_pass as _build_single_pass_runtime,
    build_two_pass as _build_two_pass_runtime,
)
from core.workflows.encode.hw_devices import (
    select_linux_hwaccel_device,
    select_windows_hwaccel_device,
)
from core.workflows.encode.planning.command_plan import (
    build_encode_command_selection as _build_encode_command_selection_plan,
)
from core.workflows.encode.planning.metadata_plan import (
    append_container_metadata_args as _append_container_metadata_args_plan,
    materialize_container_metadata_inputs as _materialize_container_metadata_inputs_plan,
    prepare_container_metadata_inputs as _prepare_container_metadata_inputs_plan,
)
from core.workflows.encode.planning.encode_plan import build_encode_plan as _build_encode_plan_data
from core.workflows.encode.planning.offsets import (
    build_offset_specs as _build_offset_specs_plan,
    track_offset_ms as _track_offset_ms_plan,
    track_time_offset_mode_lookup as _track_time_offset_mode_lookup_plan,
    track_time_offset_calibration_lookup as _track_time_offset_calibration_lookup_plan,
    subtitle_conversion_lookup,
    subtitle_edits_lookup,
    unmade_subtitle_rewrite,
    video_map_arg as _video_map_arg_plan,
)
from core.workflows.encode.planning.preview import (
    format_preview_command as _format_preview_command_plan,
    format_preview_commands as _format_preview_commands_plan,
    preview_comment as _preview_comment,
)
from core.workflows.encode.planning.track_assembly import (
    resolve_track_assembly as _resolve_track_assembly_plan,
)
from core.workflows.encode.planning.sources import (
    resolve_source_layout as _resolve_source_layout,
    source_input_index_map as _source_input_index_map_plan,
)
from core.workflows.encode.planning.subtitles import (
    probe_stream_indices as _probe_stream_indices_plan,
    resolve_subtitle_tracks_for_encode as _resolve_subtitle_tracks_for_encode_plan,
)
from core.workflows.encode.hdr_policy import hdr_warnings as _hdr_warnings
from core.workflows.encode.hdr10plus_output import generates_hdr10plus as _generates_hdr10plus
from core.workflows.encode.hdr10plus_output import outputs_dynamic_hdr as _outputs_dynamic_hdr
from core.bluray_dovi import BluRayDolbyVision
from core.frame_count import stream_fps as _stream_fps
from core.file_types import MPEGTS_SUFFIXES, RAW_ANNEXB_SUFFIXES, RAW_HEVC_SUFFIXES
from core.inspector import SDR_TRANSFERS
from core.dovi_profile_detector import DoviProfileDetector as _DoviProfileDetector
from core.dovi_profile_detector import DoviSubProfile as _DoviSubProfile
from core.workflows.encode.dovi_policy import (
    NORMALIZE_P81 as _NORMALIZE_P81,
    DoviPlan as _DoviPlan,
    dovi_transfer_error as _dovi_transfer_error,
    resolve_dovi_plan as _resolve_dovi_plan,
    sub_profile_from_value as _sub_profile_from_value,
)
from core.workflows.encode.domain.codecs import output_hdr_transfer as _output_hdr_transfer
from core.workflows.encode.domain.codecs import preset_problem as _preset_problem
from core.workflows.encode.domain.codecs import resolve_output_bit_depth as _resolve_output_bit_depth
from core.workflows.encode.domain.codecs import vulkan_filters_compatible as _vulkan_filters_compatible
from core.workflows.encode.vulkan import VulkanCapability as _VulkanCapability
from core.workflows.encode.vulkan import detect_vulkan as _detect_vulkan
from core.workflows.encode.vulkan import vulkan_parallelism as _vulkan_parallelism
from core.workflows.encode.runtime.frame_timing import (
    frame_count_is_measured as _frame_count_is_measured,
    frames_are_missing as _frames_are_missing,
    sampled_cadence_is_regular as _sampled_cadence_is_regular,
)
from core.workflows.encode.runtime.frame_count_guard import FrameCountGuard as _FrameCountGuard
from core.workflows.encode.runtime.dovi_static_hdr import (
    estimate_static_hdr_from_rpu as _estimate_static_hdr_from_rpu,
)
from core.workflows.encode.runtime.nvencc_p5 import (
    binary_signature as _binary_signature,
    nvencc_features as _nvencc_features,
    nvencc_p5_features as _nvencc_p5_features,
    run_nvencc_p5_probe as _run_nvencc_p5_probe,
)
from core.workflows.encode.planning.size_budget import (
    SizeBudget,
    SizeBudgetProbes,
    compute_size_budget as _compute_size_budget,
    size_target_errors as _size_target_errors,
    size_target_warnings as _size_target_warnings,
    stream_bitrate_bps as _stream_bitrate_from_info,
    stream_duration_s as _stream_duration_from_info,
    stream_pixel_rate as _stream_pixel_rate_from_info,
)
from core.workflows.encode.planning.storage_plan import plan_storage as _plan_storage
from core.workflows.encode.runtime.storage_guard import WriteSpace, disk_full_error as _disk_full_error, produced_bytes
from core.workflows.encode.runtime.storage_guard import storage_forecast as _storage_forecast_runtime
from core.workflows.merge_dovi_storage import StoragePhase
from core.workflows.encode.planning.validation import (
    is_dir_writable as _is_dir_writable_plan,
    validate_encode_config as _validate_encode_config_plan,
    video_settings_errors as _video_settings_errors_plan,
)
from core.output_commit import ExistingPolicy, OutputBusyError, OutputReservation
from core.workflows.encode.models import (
    EncodeConfig, EncodeError, EncodePreviewCapture, EncodePreviewMode, EncodePreviewRequest, EncodePreviewResult,
    PREVIEW_FRAME_MIN_OFFSET_S, PREVIEW_FRAME_TAIL_OFFSET_S,
    PREVIEW_VIDEO_THUMBNAIL_COUNT, QualityMode,
    VideoEncodeSettings,
)
from core.workflows.encode.output_contract import (
    build_encode_output_contract, dovi_record_video_indexes as _dovi_record_video_indexes,
)
from core.matroska.editors.dovi import (
    DolbyVisionConfigRecord, MatroskaDoviBlockAdditionEditor, minimum_dovi_level, sanitize_dovi_level,
)
from core.matroska.contract import ExpectedMatroskaAttachment
from core.matroska.reader import MatroskaReader
from core.workflows.common.matroska_finalize import MatroskaOutputTransaction, PostAction
from core.workflows.common.validation_override import ValidationOverride
from core.workflows.encode.planning.plan_models import (
    EncodePlan as _EncodePlan,
    FinalTrackInput,
    MaterializedContainerMetadataPlan as _MaterializedContainerMetadataPlan,
    ResolvedTrackAssembly as _ResolvedTrackAssembly,
)
from core.workflows.common.ffmpeg_runtime import ffmpeg_version_log_line, matroska_output_args
from core.workflows.common.native_stream_inputs import is_streamable_source
from core.workflows.remux_models import normalize_mux_backend as _normalize_mux_backend

#: Aperçu image : durée encodée au-delà de l'instant demandé (au moins deux images, tampon des encodeurs).
_PREVIEW_IMAGE_MARGIN_S = 0.5
#: Aperçu image : l'image clé de découpe est cherchée d'abord dans cette durée avant l'instant demandé (sinon depuis
#: le début de la source) ; la première lecture de paquets s'étend d'autant après l'instant.
_PREVIEW_PROBE_WINDOW_S = 30
#: Tolérance d'arrondi des horodatages (Matroska : milliseconde) entre l'instant demandé et celui d'une image.
_PREVIEW_PTS_TOLERANCE_S = 0.0005

# Points d'injection historiques utilisés par les tests et extensions internes.
_VideoTrackPreparationOrchestrator = _runtime_helpers.VideoTrackPreparationOrchestrator
_VideoTrackPrepTask = _runtime_helpers.VideoTrackPrepTask


def _qt_direct_connection_type():
    connection_type = getattr(Qt, "ConnectionType", None)
    if connection_type is not None:
        direct = getattr(connection_type, "DirectConnection", None)
        if direct is not None:
            return direct
    return getattr(Qt, "DirectConnection", None)


def _connect_direct(signal, slot) -> None:
    direct = _qt_direct_connection_type()
    if direct is None:
        signal.connect(slot)
        return
    signal.connect(slot, direct)


def _is_prepared_attachment_entry(entry: Path) -> bool:
    """Pièces jointes préparées dans le dossier de travail (covers TMDB, extraites des sources)."""
    return entry.name == "attachments" or entry.name.startswith("enc_attachments_")


def _restore_measures_light_levels(video: VideoEncodeSettings) -> bool:
    """Restauration ou Netteté d'une source PQ avec HDR10 écrit, valeurs non saisies, sortie HEVC : MaxCLL/MaxFALL mesurés
    pendant l'encodage (``_prepare_restore_statistics``)."""
    from core.fel.preparation import measures_light_levels

    pq = video.p5_to_hdr10 or str(video.source_color_transfer or "").strip().lower() == "smpte2084"
    return video.engine_filters() and pq and measures_light_levels(video)


def _restore_checks_dynamic_metadata(video: VideoEncodeSettings) -> bool:
    """Restauration ou Netteté d'une source PQ avec copie Dolby Vision / HDR10+ : métadonnées copiées contrôlées après
    l'encodage (``dynamic_metadata_adequacy``)."""
    pq = video.p5_to_hdr10 or str(video.source_color_transfer or "").strip().lower() == "smpte2084"
    return video.engine_filters() and pq and _outputs_dynamic_hdr(video)


def _interpolation_decode_cmd(
    decode_cmd: list[str],
    info: _InterpolationSource,
    video: VideoEncodeSettings | None = None,
) -> list[str]:
    """Décodage y4m aligné trame à trame pour RIFE.

    ``-fps_mode passthrough`` : aucune trame dupliquée ou supprimée par ffmpeg
    (les métadonnées dynamiques sont indexées par trame) ; un seul ``fps=`` :
    source VFR normalisée CFR à sa cadence nominale, ou au double après YADIF
    « une image par champ » (``decode_normalization_rate``).
    """
    cmd = list(decode_cmd)
    rate = _decode_normalization_rate(info, video) if video is not None else info.cfr_rate
    restore_format = f"format={_RESTORE_DECODE_FORMAT}" if video is not None and video.engine_filters() else ""

    def insert_before_output(args: list[str]) -> None:
        # options de sortie : avant ``-f yuv4mpegpipe`` (sinon avant la sortie)
        at = cmd.index("-f") if "-f" in cmd else max(1, len(cmd) - 1)
        cmd[at:at] = args

    # un seul fps= (source VFR, YADIF par champ), puis 10 bits sous Restauration ou Netteté (précision de sortie)
    extra = ",".join(part for part in (f"fps={rate}" if rate else "", restore_format) if part)
    if extra:
        if "-vf" in cmd:
            index = cmd.index("-vf") + 1
            cmd[index] = f"{cmd[index]},{extra}"
        else:
            insert_before_output(["-vf", extra])
    if "-fps_mode" not in cmd:
        insert_before_output(["-fps_mode", "passthrough"])
    return cmd


# Compatibilité : le budget est calculé par planning.size_budget.
_SizeBudget = SizeBudget

# Une seule sonde Vulkan à la fois : l'aperçu de commande et le lancement peuvent la demander ensemble.
_VULKAN_PROBE_LOCK = threading.Lock()


def _source_depth_label(video: VideoEncodeSettings) -> str:
    if video.p5_to_hdr10:
        return "10 bits"
    return f"{video.source_bit_depth} bits" if video.source_bit_depth else "de profondeur inconnue"


class EncodeWorkflow(QObject):
    """
    Construit et exécute un encodage ffmpeg.

    Usage :
        wf = EncodeWorkflow(ffmpeg_bin="ffmpeg")
        cmd  = wf.build_command_single(config)   # list[str] — aperçu
        cmds = wf.build_command(config)           # list[str] ou list[list[str]]
        errors = wf.validate(config)
        signals = wf.run(config)

    Signaux :
        log_message(level, message)

    API étendue (préfixe `_`, testable mais non publique) :
      - Hooks d'orchestration : `_run_with_preparation`, `_run_with_metadata_inject`,
        `_run_multi_video_pipeline`, `_run_two_pass`, `_check_cancelled`.
      - Builders FFmpeg internes : `_build_video_only_cmd`,
        `_build_video_only_cmd_for_track`, `_build_video_only_two_pass`,
        `_build_video_only_two_pass_for_track`,
        `_build_multi_video_track_encode_commands`,
        `_build_runtime_single_pass_with_sync`,
        `_build_runtime_two_pass_with_sync`, `_build_track_meta_args`.
      - Sondes / décisions : `_strict_interleave`,
        `_detect_source_dynamic_hdr_presence`, `_bind_nfo_write`.
      - Attributs init exposés pour assertion de configuration : `_runner`,
        `_ffmpeg_threads`, `_max_parallel_video_encodes`, `_ram_buffer_threshold_pct`,
        `_generate_nfo`, `_postprocess_service`, `_bins`, `_mediainfo_bin`,
        `_muxing_post_action`.

    Toutes les autres méthodes `_xxx` sont des wrappers triviaux vers
    `core/workflows/common/`, `domain/`, `planning/` ou `runtime/` ; leur
    suppression est planifiée au Step 9 du PLAN_REFONTE.
    """

    log_message = Signal(str, str)
    static_hdr_estimate_ready = Signal(str, object)
    static_hdr_estimate_failed = Signal(str, str)
    #: Encodage en échec lancé avec ``retain_failed_work_dir`` : dossier de travail gardé
    #: (RetainedProcessWorkDir), l'utilisateur choisit de le conserver ou de le supprimer.
    failed_work_dir_retained = Signal(object)

    def __init__(
        self,
        ffmpeg_bin:                str  = "ffmpeg",
        dovi_tool_bin:             str  = "dovi_tool",
        hdr10plus_bin:             str  = "hdr10plus_tool",
        mediainfo_bin:             str  = "mediainfo",
        ram_buffer_threshold_pct:  int  = 15,
        ffmpeg_threads:            int | None = None,
        max_parallel_video_encodes: int | None = 1,
        x265_frame_threads:        int | None = 0,
        parent: QObject | None         = None,
        *,
        writing_application:       str  = "",
        generate_nfo:              bool = True,
        nvencc_bin:                str | None = None,
        rife_bin:                  str | None = None,
        sync_rewrite_enabled:      bool = False,
        aac_bitrate_per_channel_kbps: int = 96,
        eac3_bitrate_per_channel_kbps: int = 96,
        regenerate_statistics: bool = True,
        ffprobe_bin:               str | None = None,
        measurement_cache_dir:     Path | None = None,
    ) -> None:
        super().__init__(parent)
        self._ffmpeg = ffmpeg_bin
        # Cache des mesures de l'image du HDR Studio (``app_data_dir/hdr_inspection``) : HDR10+ généré.
        self._measurement_cache_dir: Path | None = Path(measurement_cache_dir) if measurement_cache_dir else None
        # FFprobe configuré (réglage tools/ffprobe) ; sans valeur explicite, celui
        # placé à côté de FFmpeg. Un FFmpeg système choisi pour le matériel ne
        # remplace jamais un FFprobe explicite.
        self._ffprobe_explicit: str | None = ffprobe_bin or None
        self._bins: dict[str, str] = {
            "dovi_tool":      dovi_tool_bin,
            "hdr10plus_tool": hdr10plus_bin,
            "mediainfo":      mediainfo_bin,
        }
        self._bins["ffprobe"] = self._ffprobe_path()
        # NVEncC est optionnel : None signifie "pas configuré". Stocké séparément
        # pour permettre une vérification explicite avant d'invoquer le pipeline
        # ffmpeg → NVEncC → ffmpeg.
        self._nvencc_bin: str | None = nvencc_bin
        # muxiveo-rife (interpolation d'images) : optionnel, None = indisponible.
        self._rife_bin: str | None = rife_bin
        self._rife_trt_plugin = ""
        self._rife_trt_cache = ""
        #: Jeton des sondes internes posé par une opération headless (``set_probe_cancel_event``).
        self._probe_cancel_event: threading.Event | None = None
        # Cache mémoire : évite de ré-exécuter ffprobe/mediainfo à chaque
        # reconstruction d'aperçu (preview_command peut être appelé des dizaines
        # de fois pour le même fichier lors de changements UI).
        # Clé : (abs_path, mtime_ns, size). Invalide automatiquement si le
        # fichier a été modifié.
        self._hdr_metadata_service = HdrMetadataProbeService(
            ffmpeg_bin=lambda: self._ffmpeg,
            tool_bin=lambda name: self._bins.get(name) or name,
            ffprobe_bin=self._ffprobe_path,
        )
        self._static_hdr_estimator = _StaticHdrEstimateService(ffmpeg_bin=self._ffmpeg)
        self._generate_nfo = generate_nfo
        self._validation_override: ValidationOverride | None = None
        self._sync_rewrite_enabled = bool(sync_rewrite_enabled)
        self._sync_rewrite_audio_bitrates = {
            "aac": int(aac_bitrate_per_channel_kbps or 96),
            "ac3": int(eac3_bitrate_per_channel_kbps or 96),
            "eac3": int(eac3_bitrate_per_channel_kbps or 96),
        }
        self._runner = ToolRunner(max_workers=1, parent=self)
        self._ram_buffer_threshold_pct = max(0, min(ram_buffer_threshold_pct, 90))
        self._ffmpeg_threads = _normalize_ffmpeg_thread_count(ffmpeg_threads)
        self._max_parallel_video_encodes = _normalize_max_parallel_video_encodes(max_parallel_video_encodes)
        self._x265_frame_threads = _normalize_x265_frame_threads(x265_frame_threads)
        self._writing_application = writing_application.strip()
        self._postprocess_service = RemuxPostprocessService(
            ffprobe_bin=self._ffprobe_path(),
        )
        from core.workflows.common.matroska_finalize import MatroskaMuxingAppPostAction
        from core.workflows.common.matroska_finalize import MatroskaLanguagePostAction
        from core.workflows.common.matroska_finalize import MatroskaTrackEnabledPostAction
        from core.workflows.common.matroska_finalize import MatroskaTrackStatisticsPostAction
        self._muxing_post_action = MatroskaMuxingAppPostAction(
            app_prefix=MatroskaMuxingAppPostAction.default_prefix(APP_VERSION_LABEL),
            log_cb=self.log_message.emit,
        )
        self._language_post_action = MatroskaLanguagePostAction(
            log_cb=self.log_message.emit,
        )
        self._track_enabled_post_action = MatroskaTrackEnabledPostAction(
            log_cb=self.log_message.emit,
        )
        self._statistics_post_action = MatroskaTrackStatisticsPostAction(
            writing_app=MatroskaMuxingAppPostAction.default_prefix(APP_VERSION_LABEL),
            log_cb=self.log_message.emit,
            enabled=regenerate_statistics,
        )
        self._failed_work_dir_retention = FailedWorkDirRetention()
        self._signal_binding_service = _SignalBindingService(
            _SignalBindingServiceCallbacks(
                write_nfo=lambda output: write_mediainfo_nfo(
                    output,
                    log_cb=self.log_message.emit,
                    mediainfo_bin=self._bins.get("mediainfo") or "mediainfo",
                ),
                remove_path=remove_path,
                retain_failed=self._retain_failed_work_dir,
            )
        )

    def _forget_dovi_detection(self) -> None:
        """Sous-profils DV et replis dovi_tool déjà tentés : à refaire avec les nouveaux outils."""
        self.__dict__.pop("_dovi_sub_profile_cache", None)
        self.__dict__.pop("_dovi_tool_fallback_done", None)

    def set_ffmpeg(self, ffmpeg_bin: str) -> None:
        """Met à jour le binaire ffmpeg utilisé pour l'encodage (ex: ffmpeg système pour HW)."""
        previous_ffprobe = self._ffprobe_path()
        if ffmpeg_bin != self._ffmpeg:
            self._forget_dovi_detection()
        self._ffmpeg = ffmpeg_bin
        self._bins["ffprobe"] = self._ffprobe_path()
        self._postprocess_service.set_ffprobe_bin(self._bins["ffprobe"])
        if self._bins["ffprobe"] != previous_ffprobe:
            # Résultats de l'ancien FFprobe : à refaire avec le nouveau binaire.
            self._hdr_metadata_service.clear_probe_caches()
        self._static_hdr_estimator = _StaticHdrEstimateService(ffmpeg_bin=self._ffmpeg)

    def set_writing_application(self, writing_application: str) -> None:
        """Met à jour la valeur du tag Multiplexing Application."""
        self._writing_application = writing_application.strip()

    def set_ffmpeg_threads(self, ffmpeg_threads: int | None) -> None:
        """Met à jour le nombre de threads passé à FFmpeg via `-threads`."""
        self._ffmpeg_threads = _normalize_ffmpeg_thread_count(ffmpeg_threads)

    def set_x265_frame_threads(self, x265_frame_threads: int | None) -> None:
        """Met à jour le nombre d'images encodées en parallèle par libx265 (0 = automatique)."""
        self._x265_frame_threads = _normalize_x265_frame_threads(x265_frame_threads)

    def set_ram_buffer_threshold_pct(self, threshold_pct: int) -> None:
        """Réserve de RAM libre (%) exigée pour lancer un encodage vidéo de plus en parallèle."""
        self._ram_buffer_threshold_pct = max(0, min(int(threshold_pct), 90))

    def set_max_parallel_video_encodes(self, max_parallel_video_encodes: int | None) -> None:
        """Met à jour le niveau max de parallélisme pour la préparation multi-pistes vidéo."""
        self._max_parallel_video_encodes = _normalize_max_parallel_video_encodes(max_parallel_video_encodes)

    def set_mediainfo_bin(self, mediainfo_bin: str) -> None:
        previous = self._bins.get("mediainfo")
        self._bins["mediainfo"] = mediainfo_bin
        if previous != mediainfo_bin:
            self._hdr_metadata_service.clear_probe_caches()
            self._forget_dovi_detection()

    def set_ffprobe_bin(self, ffprobe_bin: str | None) -> None:
        """Applique le FFprobe configuré et oublie les sondes de l'ancien outil."""
        previous = self._ffprobe_path()
        self._ffprobe_explicit = ffprobe_bin or None
        self._bins["ffprobe"] = self._ffprobe_path()
        self._postprocess_service.set_ffprobe_bin(self._bins["ffprobe"])
        if previous != self._bins["ffprobe"]:
            self._hdr_metadata_service.clear_probe_caches()
            self._forget_dovi_detection()

    def set_metadata_tools(self, dovi_tool_bin: str, hdr10plus_bin: str) -> None:
        """Applique dovi_tool / hdr10plus_tool configurés (réglages enregistrés) au prochain traitement."""
        if (self._bins.get("dovi_tool"), self._bins.get("hdr10plus_tool")) == (dovi_tool_bin, hdr10plus_bin):
            return
        self._bins["dovi_tool"] = dovi_tool_bin
        self._bins["hdr10plus_tool"] = hdr10plus_bin
        self._hdr_metadata_service.clear_probe_caches()
        self._forget_dovi_detection()
        self._static_hdr_estimator = _StaticHdrEstimateService(ffmpeg_bin=self._ffmpeg)

    def set_nvencc_bin(self, nvencc_bin: str | None) -> None:
        """Met à jour le chemin vers NVEncC (None = pipeline NVEncC indisponible)."""
        self._nvencc_bin = nvencc_bin or None

    def set_rife_bin(self, rife_bin: str | None) -> None:
        """Met à jour le chemin vers muxiveo-rife (None = interpolation indisponible)."""
        self._rife_bin = rife_bin or None

    def set_rife_trt_plugin(self, plugin_dir: str | Path | None, cache_dir: str | Path | None = None) -> None:
        """Extension d'accélération NVIDIA (TensorRT) de MVO-RIFE (None = Vulkan seul).

        Transmise seulement à un muxiveo-rife qui prend en charge --trt-plugin ; il revient seul sur Vulkan si elle est
        inutilisable (GPU, pilote), l'encodage n'échoue jamais à cause d'elle.
        """
        self._rife_trt_plugin = str(plugin_dir) if plugin_dir else ""
        self._rife_trt_cache = str(cache_dir) if plugin_dir and cache_dir else ""

    def _rife_trt_args(self, video: VideoEncodeSettings | None = None,
                       source: _InterpolationSource | None = None) -> tuple[str, str]:
        """(dossier de l'extension, cache) à passer à muxiveo-rife, ("", "") si non applicable ou si la carte n'a pas assez
        de mémoire pour cette piste."""
        plugin = self._rife_trt_plugin
        if not plugin or not self._rife_bin:
            return "", ""
        capabilities = _rife_capabilities(str(shutil.which(self._rife_bin) or self._rife_bin), self._probe_cancel_event)
        if capabilities is None or not capabilities.supports("trt-plugin"):
            return "", ""
        if video is not None and source is not None and self._trt_shortage(video, source) is not None:
            return "", ""
        return plugin, self._rife_trt_cache

    def _trt_shortage(self, video: VideoEncodeSettings, source: _InterpolationSource) -> TrtShortage | None:
        """Carte trop petite pour TensorRT avec les réglages de la piste."""
        device, memory_mb = _engine_gpu_memory(str(self._rife_bin or ""), video.interpolation.gpu, self._probe_cancel_event)
        return _trt_memory_shortage(video, source, device, memory_mb)

    def trt_shortages(self, config: EncodeConfig) -> list[tuple[int, TrtShortage]]:
        """Pistes vidéo (rang) dont l'accélération TensorRT, installée et activée, est écartée faute de mémoire."""
        found: list[tuple[int, TrtShortage]] = []
        for index, video in enumerate(self._video_tracks(config), start=1):
            if video.codec == "copy" or not video.uses_engine() or not self._rife_trt_args()[0]:
                continue
            shortage = self._trt_shortage(
                video, self._interpolation_source(video, self._video_source_from_settings(config, video)))
            if shortage is not None:
                found.append((index, shortage))
        return found

    def set_generate_nfo(self, generate_nfo: bool) -> None:
        self._generate_nfo = generate_nfo

    def set_validation_override(self, callback: ValidationOverride | None) -> None:
        self._validation_override = callback

    def _validation_override_for(self, config: EncodeConfig) -> ValidationOverride | None:
        return self._validation_override if config.allow_validation_override else None

    def set_regenerate_statistics(self, enabled: bool) -> None:
        self._statistics_post_action.set_enabled(enabled)

    def set_sync_rewrite_enabled(self, enabled: bool) -> None:
        self._sync_rewrite_enabled = bool(enabled)

    def set_sync_rewrite_audio_bitrates(
        self,
        *,
        aac_bitrate_per_channel_kbps: int,
        eac3_bitrate_per_channel_kbps: int,
    ) -> None:
        self._sync_rewrite_audio_bitrates = {
            "aac": int(aac_bitrate_per_channel_kbps or 96),
            "ac3": int(eac3_bitrate_per_channel_kbps or 96),
            "eac3": int(eac3_bitrate_per_channel_kbps or 96),
        }

    def _ffmpeg_thread_args(self, thread_count: int | None = None) -> list[str]:
        effective = self._ffmpeg_threads if thread_count is None else thread_count
        return _common_ffmpeg_thread_args(effective)

    def _parallel_video_worker_thread_count(
        self,
        *,
        resource_keys: list[str],
        max_parallel: int,
    ) -> int | None:
        worker_count = min(
            max(1, len(set(resource_keys))),
            max(1, int(max_parallel)),
        )
        if worker_count <= 1:
            return None

        base_threads = (
            self._ffmpeg_threads
            if self._ffmpeg_threads > 0
            else _default_ffmpeg_thread_count()
        )
        return max(1, base_threads // worker_count)

    @staticmethod
    def _ffmpeg_progress_args() -> list[str]:
        """
        Force une progression machine stable pour l'UI.

        Les stats texte classiques (`time=...`) dépendent du build FFmpeg et du
        codec utilisé. `-progress pipe:1` garantit une sortie structurée
        (`out_time=...`) que l'UI peut parser de façon fiable.
        """
        return _common_ffmpeg_progress_args()

    def _ffprobe_path(self) -> str:
        """FFprobe effectif : configuré, sinon placé à côté du FFmpeg courant."""
        return self._ffprobe_explicit or self._ffprobe_bin_from_ffmpeg(self._ffmpeg)

    @staticmethod
    def _ffprobe_bin_from_ffmpeg(ffmpeg_bin: str) -> str:
        ffmpeg_path = Path(ffmpeg_bin)
        name = ffmpeg_path.name.lower()
        if name in {"ffmpeg", "ffmpeg.exe"}:
            return str(ffmpeg_path.with_name("ffprobe" + ffmpeg_path.suffix))
        return "ffprobe"

    @classmethod
    def _primary_video_settings(cls, config: EncodeConfig) -> VideoEncodeSettings:
        videos = cls._video_tracks(config)
        if videos:
            return videos[0]
        return VideoEncodeSettings()

    @staticmethod
    def _is_video_passthrough(config: EncodeConfig) -> bool:
        return EncodeWorkflow._primary_video_settings(config).codec == "copy"

    @classmethod
    def _uses_two_pass(cls, config: EncodeConfig) -> bool:
        return _uses_two_pass_video_domain(cls._primary_video_settings(config))

    @staticmethod
    def _wants_dynamic_hdr_copy(config: EncodeConfig) -> bool:
        """Métadonnées dynamiques en sortie : Dolby Vision copié, HDR10+ copié ou généré."""
        return _outputs_dynamic_hdr(EncodeWorkflow._primary_video_settings(config))

    @staticmethod
    def _wants_dovi_profile_normalization(config: EncodeConfig) -> bool:
        video = EncodeWorkflow._primary_video_settings(config)
        return bool(video.copy_dv and str(video.dovi_profile or "0").strip() == "2")

    @classmethod
    def _needs_metadata_inject(cls, config: EncodeConfig) -> bool:
        if cls._is_video_passthrough(config):
            # Copie : flux patché (RPU normalisé et / ou HDR10+ généré), horodatage de la piste d'origine.
            return cls._wants_dovi_profile_normalization(config) or _generates_hdr10plus(
                cls._primary_video_settings(config))
        video = EncodeWorkflow._primary_video_settings(config)
        if _is_nvencc_codec_runtime(video.codec):
            return False
        # FEL intégré : MaxCLL/MaxFALL exacts de l'image reconstruite, connus seulement après l'encodage.
        from core.fel.hdr10plus import deferred_light_levels
        return cls._wants_dynamic_hdr_copy(config) or deferred_light_levels(video)

    @staticmethod
    def _video_source_path(config: EncodeConfig) -> Path:
        video = EncodeWorkflow._primary_video_settings(config)
        return Path(video.source_path or config.source)

    @staticmethod
    def _video_stream_index(config: EncodeConfig) -> int:
        video = EncodeWorkflow._primary_video_settings(config)
        return int(getattr(video, "stream_index", 0) or 0)

    @classmethod
    def _video_map_key(cls, config: EncodeConfig) -> tuple[Path, int, str]:
        return (cls._video_source_path(config), cls._video_stream_index(config), "video")

    @classmethod
    def _backend_for_codec(cls, codec: str | None):
        return _backend_for_codec_runtime(codec)

    @classmethod
    def _backend_for_config(cls, config: EncodeConfig):
        return cls._backend_for_codec(cls._primary_video_settings(config).codec)

    def _backend_context(self, *, plan: _EncodePlan | None = None) -> _BackendContext:
        return _BackendContext(workflow=self, plan=plan)

    def _nvencc_validation_errors(
        self,
        config: EncodeConfig,
        *,
        plan: _EncodePlan | None = None,
    ) -> list[str]:
        all_video_tracks = self._video_tracks(config)
        videos = [video for video in all_video_tracks if video.codec != "copy"]
        if not any(_is_nvencc_codec_runtime(video.codec) for video in videos):
            return []

        errors: list[str] = []
        if len(all_video_tracks) != 1:
            errors.append(
                "NVEncC ne supporte pas le mode multi-pistes vidéo dans cette version."
            )
            return errors
        if len(videos) != 1 or not _is_nvencc_codec_runtime(videos[0].codec):
            errors.append(
                "NVEncC ne supporte qu'une seule piste vidéo encodée dans cette version."
            )
            return errors

        video = videos[0]
        if not self._nvencc_bin:
            errors.append("NVEncC est sélectionné mais le binaire n'est pas configuré.")
        if video.inject_hdr_meta and not supports_hdr_output(video.codec):
            errors.append(f"{video.codec} ne supporte pas les métadonnées HDR statiques.")
        if video.copy_dv and not supports_dovi(video.codec):
            errors.append(f"{video.codec} ne supporte pas Dolby Vision. Seul 'nvencc_hevc' gère Dolby Vision.")
        if _outputs_dynamic_hdr(video) and not _nvencc_supports_dynamic_hdr_runtime(video.codec):
            errors.append("Le codec NVEncC sélectionné ne supporte pas DoVi/HDR10+.")
        _ = plan
        return errors

    def _load_mediainfo_video_track(self, path: Path, stream_index: int | None = None) -> dict | None:
        return self._hdr_metadata_service.load_mediainfo_video_track(path, stream_index)

    @classmethod
    def _video_track_mapping(
        cls,
        config: EncodeConfig,
        input_path: Path | str,
        mapped_stream_index: int | None = None,
    ) -> tuple[tuple[Path, int, str], Path | str, int]:
        stream_index = cls._video_stream_index(config)
        return (
            cls._video_map_key(config),
            input_path,
            stream_index if mapped_stream_index is None else int(mapped_stream_index),
        )

    def _detect_source_dynamic_hdr_presence(
        self, source: Path, stream_index: int | None = None,
    ) -> tuple[bool, bool] | None:
        return self._hdr_metadata_service.detect_source_dynamic_hdr_presence(
            source,
            stream_index=stream_index,
            ffprobe_streams_payload=self._ffprobe_streams_payload,
            ffprobe_stream_dicts=self._ffprobe_stream_dicts,
            mediainfo_hdr_flags=self._mediainfo_hdr_flags,
            ffprobe_frame_dynamic_hdr_flags=self._ffprobe_frame_dynamic_hdr_flags,
        )

    def _offset_subtitle_is_text(self, source: Path, stream_index: int) -> bool:
        """Sous-titre texte d'une entrée décalée, d'après sa piste source (sonde de la source, playlist Blu-ray
        comprise) : même décision à l'ouverture de l'entrée et au mappage de sa piste."""
        return normalized_rewrite_codec(self._subtitle_codec_of(source, stream_index)) in REWRITE_SUBTITLE_CODECS

    def _subtitle_codec_of(self, source: Path, stream_index: int) -> str:
        """Retourne le codec (ffprobe ``codec_name``) du stream ``stream_index``.

        Retourne chaîne vide si non résolvable : le routage fera un fallback copy.
        """
        payload = self._ffprobe_streams_payload(Path(source))
        if not payload:
            return ""
        for stream in self._ffprobe_stream_dicts(payload):
            raw_idx = stream.get("index", -1)
            if isinstance(raw_idx, bool):
                continue
            if not isinstance(raw_idx, (int, float, str, bytes, bytearray)):
                continue
            try:
                idx_val = int(str(raw_idx))
            except ValueError:
                continue
            if idx_val == int(stream_index):
                return str(stream.get("codec_name", "") or "")
        return ""

    def _stream_codec_of(self, source: Path, stream_index: int, track_type: str = "") -> str:
        payload = self._ffprobe_streams_payload(Path(source))
        if not payload:
            return ""
        for stream in self._ffprobe_stream_dicts(payload):
            raw_idx = stream.get("index", -1)
            try:
                idx_val = int(str(raw_idx))
            except ValueError:
                continue
            if idx_val != int(stream_index):
                continue
            if track_type and str(stream.get("codec_type") or "") != str(track_type):
                continue
            return str(stream.get("codec_name", "") or "")
        return ""

    def _video_codec_of(self, source: Path, stream_index: int) -> str:
        """Retourne le codec vidéo ffprobe du flux demandé, ou chaîne vide."""
        payload = self._ffprobe_streams_payload(Path(source))
        if not payload:
            return ""
        for stream in self._ffprobe_stream_dicts(payload):
            raw_idx = stream.get("index", -1)
            if isinstance(raw_idx, bool):
                continue
            if not isinstance(raw_idx, (int, float, str, bytes, bytearray)):
                continue
            try:
                idx_val = int(raw_idx)
            except (TypeError, ValueError):
                continue
            if idx_val != int(stream_index):
                continue
            if str(stream.get("codec_type") or "") != "video":
                continue
            return str(stream.get("codec_name", "") or "").strip().lower()
        return ""

    def _subtitle_codec_args(
        self, subtitle_tracks: list[tuple[object, int]]
    ) -> list[str]:
        """Construit les args ``-c:s:N`` par piste selon son codec source.

        Si toutes les pistes passent en copy → retourne ``["-c:s", "copy"]``.
        Sinon : ``-c:s copy`` par défaut + ``-c:s:N srt`` pour chaque piste à
        convertir. Ordre de ``subtitle_tracks`` = ordre de sortie.
        """
        per_index: list[str] = []
        any_convert = False
        for out_idx, (src_path, stream_idx) in enumerate(subtitle_tracks):
            source_path = Path(str(src_path))
            codec = self._subtitle_codec_of(source_path, int(stream_idx))
            codec_arg, _ = plan_subtitle_codec(codec)
            if codec_arg != "copy":
                any_convert = True
                per_index.extend([f"-c:s:{out_idx}", codec_arg])
        if not any_convert:
            return ["-c:s", "copy"]
        return ["-c:s", "copy", *per_index]

    def _ffprobe_streams_payload(self, source: Path) -> dict[str, object] | None:
        payload = self._hdr_metadata_service.ffprobe_streams_payload(source)
        if payload and Path(source).suffix.lower() in RAW_ANNEXB_SUFFIXES and (rate := self._raw_frame_rate(Path(source))):
            # Flux brut : FFprobe annonce 25 i/s en moyenne, faute d'horodatages.
            payload = {**payload, "streams": [{**stream, "r_frame_rate": rate, "avg_frame_rate": rate}
                                              for stream in self._ffprobe_stream_dicts(payload)]}
        return payload

    def remember_ffprobe_payload(
        self,
        source: Path,
        payload: dict[str, object] | None,
        *,
        source_key: tuple[str, int, int] | None = None,
    ) -> None:
        """Réutilise le JSON ffprobe de l'inspection pour les plans de cette source."""
        self._hdr_metadata_service.remember_ffprobe_payload(Path(source), payload, source_key=source_key)

    @staticmethod
    def _source_cache_key(source: Path) -> tuple[str, int, int] | None:
        return HdrMetadataProbeService.source_cache_key(source)

    @staticmethod
    def _ffprobe_stream_dicts(payload: dict[str, object]) -> list[dict[str, object]]:
        return HdrMetadataProbeService.ffprobe_stream_dicts(payload)

    def _ffprobe_frame_dynamic_hdr_flags(
        self,
        source: Path,
        *,
        max_frames: int = 240,
        stream_index: int | None = None,
    ) -> tuple[bool, bool] | None:
        return self._hdr_metadata_service.ffprobe_frame_dynamic_hdr_flags(
            source,
            max_frames=max_frames,
            stream_index=stream_index,
        )

    def _mediainfo_hdr_flags(self, source: Path, stream_index: int | None = None) -> tuple[bool, bool] | None:
        return self._hdr_metadata_service.mediainfo_hdr_flags(source, stream_index)

    def _build_master_display_for_primaries(self, primaries_label: str) -> str:
        return self._hdr_metadata_service.build_master_display_for_primaries(primaries_label)

    def _color_primaries_label(self, source: Path, stream_index: int | None = None) -> str:
        return self._hdr_metadata_service.color_primaries_label(source, stream_index)

    def _extract_static_hdr_via_ffprobe(self, source: Path, stream_index: int | None = None) -> tuple[str, str]:
        return self._hdr_metadata_service.extract_static_hdr_via_ffprobe(source, stream_index)

    def _extract_static_hdr_metadata(self, source: Path, stream_index: int | None = None) -> tuple[str, str]:
        return self._hdr_metadata_service.extract_static_hdr_metadata(source, stream_index)

    def _normalize_dynamic_hdr_config(self, config: EncodeConfig, *, dry_run: bool = False) -> EncodeConfig:
        return DynamicHdrConfigNormalizer(
            self._dynamic_hdr_normalizer_callbacks(dry_run=dry_run)
        ).normalize_single(config)

    def _normalize_dynamic_hdr_multi(self, config: EncodeConfig, *, dry_run: bool = False) -> EncodeConfig:
        return DynamicHdrConfigNormalizer(
            self._dynamic_hdr_normalizer_callbacks(dry_run=dry_run)
        ).normalize_multi(config)

    def _dynamic_hdr_normalizer_callbacks(self, *, dry_run: bool = False) -> DynamicHdrNormalizerCallbacks:
        """``dry_run`` (aperçu) : journal muet ; HDR10 d'une source P5 laissé à l'estimation RPU du lancement."""
        return DynamicHdrNormalizerCallbacks(
            log=(lambda _level, _message: None) if dry_run else self.log_message.emit,
            defer_static_hdr=(lambda video: bool(video.p5_to_hdr10)) if dry_run else None,
            wants_dynamic_hdr_copy=self._wants_dynamic_hdr_copy,
            is_video_passthrough=self._is_video_passthrough,
            primary_video_settings=self._primary_video_settings,
            video_tracks=self._video_tracks,
            video_source_path=self._video_source_path,
            video_source_from_settings=self._video_source_from_settings,
            detect_source_dynamic_hdr_presence=self._detect_source_dynamic_hdr_presence,
            extract_static_hdr_metadata=self._extract_static_hdr_metadata,
            extract_static_hdr_via_ffprobe=self._extract_static_hdr_via_ffprobe,
            color_primaries_label=self._color_primaries_label,
            build_master_display_for_primaries=self._build_master_display_for_primaries,
        )

    # ------------------------------------------------------------------
    # Construction de la commande
    # ------------------------------------------------------------------

    def build_command(self, config: EncodeConfig) -> list[str] | list[list[str]]:
        """
        Retourne une commande (list[str]) ou deux commandes pour la double passe (list[list[str]]).
        """
        config = self.resolve_source_color_transfer(config)
        plan = self._build_encode_plan(config)
        commands = self._backend_for_config(config).build_preview(
            config,
            ctx=self._backend_context(plan=plan),
        )
        if len(commands) <= 1:
            return list(commands[0]) if commands else []
        return [list(cmd) for cmd in commands]

    def build_command_single(self, config: EncodeConfig) -> list[str]:
        """Toujours une seule commande — pour l'aperçu UI.

        En mode NVEncC, l'aperçu retourne la commande d'encode native, suivie
        au runtime d'un remux ffmpeg séparé.
        """
        config = self.resolve_source_color_transfer(config)
        plan = self._build_encode_plan(config)
        return list(
            self._backend_for_config(config).build_single_preview(
                config,
                ctx=self._backend_context(plan=plan),
            )
        )

    def _build_nvencc_pipeline_commands(
        self, config: EncodeConfig,
    ) -> list[list[str]] | None:
        return _build_nvencc_pipeline_commands_runtime(
            config,
            nvencc_bin=self._nvencc_bin,
            ffmpeg_bin=self._ffmpeg,
            video_tracks=self._video_tracks,
            resolve_input_routing=self._resolve_nvencc_input_routing,
            wrap_decode_with_interpolation=self._wrap_decode_with_interpolation,
        )

    def _build_runtime_nvencc_remux_cmd(
        self,
        config: EncodeConfig,
        encoded_video: Path,
        *,
        video_offset_ms: int = 0,
        chapter_materialize_dir: Path | None = None,
        signals: TaskSignals | None = None,
        plan: _EncodePlan | None = None,
    ) -> list[str]:
        return _NvenccRuntimeRemuxBuilder(
            _NvenccRuntimeRemuxBuilderCallbacks(
                ffmpeg_bin=self._ffmpeg,
                ffmpeg_progress_args=self._ffmpeg_progress_args,
                ffmpeg_thread_args=self._ffmpeg_thread_args,
                offset_input_args=self._offset_input_args,
                build_encode_plan=self._build_encode_plan,
                strict_interleave=self._strict_interleave,
                materialize_container_metadata_inputs=self._materialize_container_metadata_inputs,
                append_offset_aux_inputs=self._append_offset_aux_inputs,
                append_stream_maps_and_attachments=self._append_stream_maps_and_attachments,
                append_strict_interleave_mux_flags=self._append_strict_interleave_mux_flags,
                append_container_metadata_args=self._append_container_metadata_args,
                resolve_track_assembly_and_offset_remap=self._resolve_track_assembly_and_offset_remap,
            )
        ).build(
            config,
            encoded_video,
            video_offset_ms=video_offset_ms,
            chapter_materialize_dir=chapter_materialize_dir,
            signals=signals,
            plan=plan,
        )

    def _build_direct_output_commands(
        self,
        config: EncodeConfig,
        *,
        chapter_materialize_dir: Path | None = None,
    ) -> list[str] | list[list[str]]:
        selection = _build_encode_command_selection_plan(
            config,
            plan=self._build_encode_plan(config),
            # Moteur vidéo avec injection de métadonnées dynamiques : pipeline montré comme au lancement.
            is_multi_video=lambda cfg: self._is_multi_video(cfg) or self._needs_split_video_encode(cfg) or (
                self._needs_metadata_inject(cfg) and self._primary_video_settings(cfg).uses_engine()),
            uses_two_pass=self._uses_two_pass,
            build_multi_video_preview=self._build_multi_video_command_preview,
            build_two_pass=self._build_two_pass,
            build_single_pass=self._build_single_pass,
            chapter_materialize_dir=chapter_materialize_dir,
        )
        if len(selection.commands) <= 1:
            return list(selection.preview_command)
        return [list(cmd) for cmd in selection.commands]

    def _run_nvencc_pipe_commands(
        self,
        *,
        decode_cmd: list[str],
        encode_cmd: list[str],
        cwd: Path,
        signals: TaskSignals,
    ) -> str:
        return _NvenccPipeExecutor().run(
            decode_cmd=decode_cmd,
            encode_cmd=encode_cmd,
            cwd=cwd,
            signals=signals,
        )

    def _wrap_decode_with_interpolation(
        self,
        decode_cmd: list[str],
        video: VideoEncodeSettings,
        source: Path,
    ) -> list[str]:
        """Ajoute l'étage muxiveo-rife derrière un décodage y4m (pipeline NVEncC)."""
        if not video.uses_engine():
            return decode_cmd
        if not self._rife_bin:
            raise EncodeError("Moteur muxiveo-rife introuvable (interpolation d'images, débruitage MVO-R2, Netteté).")
        settings = video.interpolation
        info = self._interpolation_source(video, source)
        trt_plugin, trt_cache = self._rife_trt_args(video, info)
        rife = _build_rife_stage(
            self._rife_bin,
            factor=settings.factor,
            target_fps=settings.target_fps,
            quality=settings.quality,
            source=info,
            scene_threshold=settings.scene_threshold,
            gpu=settings.gpu,
            mode=settings.mode,
            tta=settings.tta_passes(),
            trt_plugin=trt_plugin,
            trt_cache=trt_cache,
            interpolate=video.interpolates(),
            restore_args=_engine_filter_args(video, info, rife_bin=self._rife_bin or "",
                                             cancel_event=self._probe_cancel_event),
            cancel_event=self._probe_cancel_event,
        )
        return _PipelineCommand(rife, [_interpolation_decode_cmd(decode_cmd, info, video)])

    def _run_nvencc_direct_output(
        self,
        config: EncodeConfig,
        cleanup_paths: list[Path],
        *,
        prep_signals: TaskSignals | None = None,
        plan: _EncodePlan | None = None,
        mux_decision: _EncodeMuxDecision | None = None,
    ) -> TaskSignals:
        native_mux = mux_decision is not None and mux_decision.selected == "native"
        return _NvenccDirectOutputRunner(
            _NvenccDirectOutputRunnerCallbacks(
                ffmpeg_bin=self._ffmpeg,
                nvencc_bin=self._nvencc_bin,
                check_cancelled=self._check_cancelled,
                log_step=self._log_step,
                log_info=lambda message: self.log_message.emit("INFO", message),
                log_warn=lambda message: self.log_message.emit("WARN", message),
                primary_video_settings=self._primary_video_settings,
                video_source_path=self._video_source_path,
                video_stream_index=self._video_stream_index,
                build_encode_plan=self._build_encode_plan,
                resolve_input_routing=self._resolve_nvencc_input_routing,
                build_runtime_remux_cmd=self._build_runtime_nvencc_remux_cmd,
                run_cmd=lambda cmd, cwd, label, progress_cb, signals: self._runner._run_cmd(
                    cmd,
                    cwd=cwd,
                    label=label,
                    progress_cb=progress_cb,
                    progress_pct_cb=(signals.progress_pct.emit if signals is not None else None),
                    signals=signals,
                ),
                finalize_ffmpeg=self._finalize_ffmpeg_output,
                native_assemble=self._native_assemble_nvencc if native_mux else None,
                bins=dict(self._bins),
                wrap_decode_with_interpolation=self._wrap_decode_with_interpolation,
                check_external_rpu=self._check_external_rpu,
                validation_override=self._validation_override_for(config),
                count_video_frames=lambda path, signals=None: self._frame_count_guard(signals).source_frame_count(path),
                regenerate_hdr10plus=self._regenerate_hdr10plus,
                source_frame_count=lambda path, stream, exact=False, signals=None: self._frame_count_guard(
                    signals).source_frame_count(path, stream, exact=exact),
            )
        ).run(
            config,
            cleanup_paths,
            prep_signals=prep_signals,
            plan=plan,
        )

    @staticmethod
    def _plan_resolved_subtitles(plan: _EncodePlan | None) -> list[tuple[Path, int]] | None:
        """Sous-titres résolus du plan (toutes sources) pour l'assemblage natif.

        ``None`` quand aucun plan complet n'est disponible : l'assembleur
        applique alors sa résolution native équivalente multi-sources.
        """
        if plan is None or not plan.subtitles_resolved:
            return None
        return [(Path(path), int(index)) for path, index in plan.resolved_subtitle_tracks]

    def _native_assemble_nvencc(
        self,
        config: EncodeConfig,
        *,
        intermediate: Path,
        video_offset_ms: int,
        signals: TaskSignals,
        plan: _EncodePlan | None = None,
        work_dir: Path,
        reader: MatroskaReader | None = None,
    ) -> None:
        """Adaptateur : assemble la sortie NVEncC via le contrat partagé."""
        _assemble_encode_output_native(
            config,
            video_artifacts=[
                _NativeVideoArtifactRef(Path(intermediate), 0, int(video_offset_ms or 0), reencoded=True,
                                        timeline_source=self._video_source_path(config),
                                        source_stream_index=self._video_stream_index(config), reader=reader),
            ],
            validation_override=self._validation_override_for(config),
            resolved_subtitles=self._plan_resolved_subtitles(plan),
            track_metadata=(plan.track_metadata if plan is not None else None),
            work_dir=Path(work_dir),
            signals=signals,
            run_cmd=lambda cmd, label: self._runner._run_cmd(
                cmd,
                signals=signals,
                cwd=None,
                label=label,
                progress_cb=signals.progress.emit,
            ),
            log=self.log_message.emit,
            ffmpeg_bin=self._ffmpeg,
            ffprobe_bin=self._ffprobe_path(),
            sync_rewrite=self._native_sync_rewrite(signals),
            ocr_converter=self._native_ocr_converter(signals, config),
        )

    def _native_assemble_multi(
        self,
        config: EncodeConfig,
        *,
        prepared_inputs: list,
        track_specs: list,
        signals: TaskSignals,
        plan: _EncodePlan | None = None,
        work_dir: Path,
    ) -> None:
        """Adaptateur : assemble les artefacts multi-vidéo via le contrat partagé."""
        refs: list[_NativeVideoArtifactRef] = []
        for spec, prepared in zip(track_specs, prepared_inputs):
            if str(spec.video.codec or "").strip().lower() == "copy" and _generates_hdr10plus(spec.video):
                # Copie patchée (HDR10+ généré) : départ de l'intermédiaire ramené à celui de la piste source.
                shift_s = (_stream_start_time(self._ffprobe_path(), Path(spec.source), int(spec.stream_index))
                           - _stream_start_time(self._ffprobe_path(), Path(prepared.path), 0))
                refs.append(_NativeVideoArtifactRef(
                    Path(prepared.path), 0, int(spec.offset_ms or 0) + round(1000 * shift_s),
                    timeline_source=Path(spec.source), source_stream_index=int(spec.stream_index),
                    reader=prepared.reader,
                ))
            elif str(spec.video.codec or "").strip().lower() == "copy":
                refs.append(_NativeVideoArtifactRef(
                    Path(prepared.path), int(spec.stream_index), int(spec.offset_ms or 0),
                ))
            else:
                # Départ voulu (départ du flux dans sa source + délai) moins celui que l'intermédiaire livre : appliqué
                # une fois, pour toute vidéo réencodée (l'intermédiaire peut repartir de zéro).
                artifact_start_s = _stream_start_time(self._ffprobe_path(), Path(prepared.path), 0)
                offset_ms = round(1000 * (prepared.start_offset_s - artifact_start_s))
                refs.append(_NativeVideoArtifactRef(Path(prepared.path), 0, offset_ms, reencoded=True,
                                                    timeline_source=Path(spec.source),
                                                    source_stream_index=int(spec.stream_index),
                                                    reader=prepared.reader))
        _assemble_encode_output_native(
            config,
            video_artifacts=refs,
            validation_override=self._validation_override_for(config),
            resolved_subtitles=self._plan_resolved_subtitles(plan),
            track_metadata=(plan.track_metadata if plan is not None else None),
            work_dir=Path(work_dir),
            signals=signals,
            run_cmd=lambda cmd, label: self._runner._run_cmd(
                cmd,
                signals=signals,
                cwd=None,
                label=label,
                progress_cb=signals.progress.emit,
            ),
            log=self.log_message.emit,
            ffmpeg_bin=self._ffmpeg,
            ffprobe_bin=self._ffprobe_path(),
            sync_rewrite=self._native_sync_rewrite(signals),
            ocr_converter=self._native_ocr_converter(signals, config),
        )

    def _build_encode_plan(self, config: EncodeConfig) -> _EncodePlan:
        return _build_encode_plan_data(
            config,
            resolve_subtitle_tracks=self._resolved_subtitle_tracks_for_encode,
            resolve_global_tags=self._resolve_global_tags,
            video_tracks=self._video_tracks,
            video_source_from_settings=self._video_source_from_settings,
            video_source_path=self._video_source_path,
            video_stream_index=self._video_stream_index,
            video_map_key=self._video_map_key,
        )

    def _build_multi_video_command_preview(
        self,
        config: EncodeConfig,
        *,
        plan: _EncodePlan | None = None,
    ) -> list[list[str]]:
        commands: list[list[str]] = []
        plan = plan or self._build_encode_plan(config)
        resource_keys = [
            self._video_encode_resource_key(video)
            for video in self._video_tracks(config)
            if video.codec != "copy"
        ]
        thread_count = self._parallel_video_worker_thread_count(
            resource_keys=resource_keys,
            max_parallel=self._max_parallel_video_encodes,
        )
        for idx, video in enumerate(self._video_tracks(config), start=1):
            source = self._video_source_from_settings(config, video)
            if video.codec == "copy":
                continue
            track_commands = [
                _command_preview_tokens(cmd)
                for cmd in self._build_multi_video_track_encode_commands(
                    config,
                    video,
                    source,
                    Path(f"<video_{idx}.mkv>"),
                    thread_count=thread_count,
                    for_preview=True,
                )
            ]
            if _uses_two_pass_video_domain(video):
                commands.extend(track_commands)
            else:
                commands.append(track_commands[-1])
        commands.append(self._build_multi_video_final_mux_command(config, [], plan=plan))
        return commands

    @staticmethod
    def _collect_all_sources(config: EncodeConfig) -> list[Path]:
        """Retourne les sources uniques (source principale puis extras)."""
        return list(_resolve_source_layout(config).sources)

    @staticmethod
    def _video_tracks(config: EncodeConfig) -> list[VideoEncodeSettings]:
        if config.video_tracks:
            return list(config.video_tracks)
        if config.video is not None:
            return [config.video]
        return []

    @classmethod
    def _is_multi_video(cls, config: EncodeConfig) -> bool:
        return len(cls._video_tracks(config)) > 1

    @staticmethod
    def _video_source_from_settings(config: EncodeConfig, video: VideoEncodeSettings) -> Path:
        return Path(video.source_path or config.source)

    @staticmethod
    def _video_stream_from_settings(video: VideoEncodeSettings) -> int:
        return int(getattr(video, "stream_index", 0) or 0)

    def _append_offset_aux_inputs(
        self,
        cmd: list[str],
        specs: list[_EncodeOffsetInputSpec],
        *,
        start_input_index: int,
    ) -> tuple[int, dict[tuple[Path, int, str], tuple[int, int]]]:
        # Sous-titre texte avancé : jamais de recherche.
        specs = [
            replace(spec, text_subtitle=self._offset_subtitle_is_text(Path(spec.map_key[0]), int(spec.map_key[1])))
            if spec.map_key[2] == "subtitle" else spec
            for spec in specs
        ]
        return _append_offset_aux_inputs_runtime(
            cmd,
            specs,
            start_input_index=start_input_index,
        )

    def _probe_stream_indices(self, source: Path, codec_type: str) -> list[int] | None:
        return _probe_stream_indices_plan(
            source,
            codec_type,
            ffprobe_streams_payload=self._ffprobe_streams_payload,
            ffprobe_stream_dicts=self._ffprobe_stream_dicts,
        )

    def _resolved_subtitle_tracks_for_encode(
        self,
        config: EncodeConfig,
        all_sources: list[Path],
    ) -> tuple[list[tuple[Path, int]], bool]:
        """
        Retourne la liste explicite des sous-titres à mapper et un indicateur
        de complétude de résolution.

        - subtitle_tracks explicite: résolution complète.
        - copy_subtitles=True: tentative de résolution via ffprobe sur chaque source.
          Si une source n'est pas sondable, on renvoie complete=False.
        """
        resolved = _resolve_subtitle_tracks_for_encode_plan(
            config,
            all_sources,
            probe_indices=self._probe_stream_indices,
        )
        return list(resolved.tracks), resolved.complete

    def _strict_interleave(
        self,
        *,
        config: EncodeConfig,
        all_sources: list[Path],
        plan: _EncodePlan | None = None,
    ) -> bool:
        return _EncodeMultisourceSyncService(
            _EncodeMultisourceSyncCallbacks(
                log=self.log_message.emit,
                build_encode_plan=self._build_encode_plan,
                decide_strict_interleave_with_prescan=self._postprocess_service.decide_strict_interleave_with_prescan,
            )
        ).strict_interleave(config=config, all_sources=all_sources, plan=plan)

    @staticmethod
    def _append_strict_interleave_mux_flags(cmd: list[str]) -> None:
        _append_strict_interleave_mux_flags_runtime(cmd)

    def _append_stream_maps_and_attachments(
        self,
        cmd: list[str],
        config: EncodeConfig,
        *,
        source_idx: dict[Path, int],
        subtitle_copy_input_indices: list[int],
        sync_remap: dict[tuple[Path, int, str], tuple[int, int]] | None = None,
        offset_remap: dict[tuple[Path, int, str], tuple[int, int]] | None = None,
        subtitle_tracks_override: list[tuple[Path, int]] | None = None,
        force_copy_subtitles_wildcard: bool = True,
    ) -> None:
        _EncodeStreamMappingService(
            _EncodeStreamMappingCallbacks(
                subtitle_codec_args=self._subtitle_codec_args,
                offset_subtitle_is_text=self._offset_subtitle_is_text,
                describe_attachment_stream=self._describe_attachment_stream,
                default_attachment_filename=_default_attachment_filename,
            )
        ).append(
            cmd,
            config,
            source_idx=source_idx,
            subtitle_copy_input_indices=subtitle_copy_input_indices,
            sync_remap=sync_remap,
            offset_remap=offset_remap,
            subtitle_tracks_override=subtitle_tracks_override,
            force_copy_subtitles_wildcard=force_copy_subtitles_wildcard,
        )

    def _prepare_container_metadata_inputs(
        self,
        cmd: list[str],
        config: EncodeConfig,
        *,
        source_idx: dict[Path, int],
        next_input_index: int,
        plan: _EncodePlan | None = None,
        chapter_materialize_dir: Path | None = None,
        chapter_probe_source: Path | None = None,
        signals: TaskSignals | None = None,
    ) -> tuple[int, int | None, int | None]:
        """Ajoute les inputs nécessaires aux metadata (chapitres/tags) et retourne leurs index."""
        planned = _prepare_container_metadata_inputs_plan(
            cmd,
            config,
            source_idx=source_idx,
            next_input_index=next_input_index,
            container_metadata_plan=(plan.container_metadata if plan is not None else None),
            chapter_materialize_dir=chapter_materialize_dir,
            chapter_probe_source=chapter_probe_source,
            probe_duration_seconds=self._duration_probe(signals),
            write_ffmetadata_chapters=lambda entries, out_dir, duration_s: self._postprocess_service.write_ffmetadata_chapters(
                entries=entries,
                out_dir=out_dir,
                duration_s=duration_s,
            ),
        )
        return (
            planned.next_input_index,
            planned.chapter_input_index,
            planned.tag_input_index,
        )

    def _materialize_container_metadata_inputs(
        self,
        config: EncodeConfig,
        *,
        source_idx: dict[Path, int],
        next_input_index: int,
        plan: _EncodePlan | None = None,
        chapter_materialize_dir: Path | None = None,
        chapter_probe_source: Path | None = None,
        signals: TaskSignals | None = None,
    ) -> _MaterializedContainerMetadataPlan:
        return _materialize_container_metadata_inputs_plan(
            config,
            source_idx=source_idx,
            next_input_index=next_input_index,
            container_metadata_plan=(plan.container_metadata if plan is not None else None),
            chapter_materialize_dir=chapter_materialize_dir,
            chapter_probe_source=chapter_probe_source,
            probe_duration_seconds=self._duration_probe(signals),
            write_ffmetadata_chapters=lambda entries, out_dir, duration_s: self._postprocess_service.write_ffmetadata_chapters(
                entries=entries,
                out_dir=out_dir,
                duration_s=duration_s,
            ),
        )

    def _duration_probe(self, signals: TaskSignals | None) -> Callable[[Path], float | None]:
        """Sonde de durée (chapitres, estimation d'espace), tuée à l'annulation du job (``signals``)."""
        cancelled = signals._cancel_event.is_set if signals is not None else None
        return lambda source: self._postprocess_service.probe_duration_seconds(source, cancelled=cancelled)

    def _append_container_metadata_args(
        self,
        cmd: list[str],
        config: EncodeConfig,
        *,
        default_metadata_input_index: int,
        default_chapter_input_index: int,
        chapter_input_index: int | None,
        tag_input_index: int | None,
        include_copy_video_stream_passthrough: bool = False,
        plan: _EncodePlan | None = None,
    ) -> None:
        """Ajoute les options metadata/chapitres/tags/track-meta en une passe."""
        _append_container_metadata_args_plan(
            cmd,
            config,
            default_metadata_input_index=default_metadata_input_index,
            default_chapter_input_index=default_chapter_input_index,
            chapter_input_index=chapter_input_index,
            tag_input_index=tag_input_index,
            include_copy_video_stream_passthrough=include_copy_video_stream_passthrough,
            is_video_passthrough=self._is_video_passthrough,
            resolve_global_tags=self._resolve_global_tags,
            build_track_meta_args=self._build_track_meta_args,
            container_metadata_plan=(plan.container_metadata if plan is not None else None),
            encode_plan=plan,
        )

    def _sync_rewrite_service(self, signals: TaskSignals | None) -> SyncRewriteService:
        """Service de réécriture sync réelle (audio coupé/complété, sous-titres réhorodatés)."""
        return SyncRewriteService(
            ffmpeg_bin=self._ffmpeg,
            ffprobe_bin=self._ffprobe_path(),
            ffmpeg_progress_args=self._ffmpeg_progress_args(),
            ffmpeg_thread_args=self._ffmpeg_thread_args(None),
            audio_bitrate_per_channel=self._sync_rewrite_audio_bitrates,
            log_cb=lambda message: self.log_message.emit("INFO", message),
            warn_cb=lambda message: self.log_message.emit("WARN", message),
            progress_cb=(signals.progress.emit if signals is not None else None),
        )

    def _native_sync_rewrite(self, signals: TaskSignals | None) -> SyncRewriteService | None:
        """Réécriture sync réelle de l'assemblage natif ; ``None`` si désactivée."""
        return self._sync_rewrite_service(signals) if self._sync_rewrite_enabled else None

    def _native_ocr_converter(self, signals: TaskSignals | None, config: EncodeConfig) -> SyncRewriteService | None:
        """Service des conversions OCR et des retouches de l'assemblage natif (faites même réécriture désactivée) ;
        ``None`` sans elles."""
        wanted = config.subtitle_conversions or config.subtitle_edits
        return self._sync_rewrite_service(signals) if wanted else None

    def _resolve_track_assembly_and_offset_remap(
        self,
        *,
        cmd: list[str],
        config: EncodeConfig,
        plan: _EncodePlan,
        source_idx: dict[Path, int],
        track_input_paths: tuple[Path | str, ...],
        start_input_index: int,
        sync_remap: dict[tuple[Path, int, str], tuple[int, int]] | None = None,
        video_default_map: tuple[int, int] | None = None,
        video_fallback_input: Path | str | None = None,
        allow_sync_rewrite: bool = False,
        sync_rewrite_work_dir: Path | None = None,
        signals: TaskSignals | None = None,
        include_video: bool = True,
        rewrite_types: tuple[str, ...] = ("audio", "subtitle"),
    ) -> tuple[_ResolvedTrackAssembly, dict[tuple[Path, int, str], tuple[int, int]]]:
        track_assembly = _resolve_track_assembly_plan(
            config,
            plan,
            source_idx=source_idx,
            track_input_paths=track_input_paths,
            sync_remap=sync_remap,
            video_default_map=video_default_map,
            video_fallback_input=video_fallback_input,
            include_video=include_video,
        )
        offset_lookup = dict(plan.offset_lookup)
        offset_mode_lookup = _track_time_offset_mode_lookup_plan(config)
        calibration_lookup = _track_time_offset_calibration_lookup_plan(config)
        rewrite_remap: dict[tuple[Path, int, str], tuple[int, int]] = {}
        timestamp_offsets: dict[Path, float] = {}
        conversions = subtitle_conversion_lookup(config)
        subtitle_edits = subtitle_edits_lookup(config)
        required = conversions.keys() | subtitle_edits.keys()  # réécrites même réécriture désactivée
        if (allow_sync_rewrite and not self._sync_rewrite_enabled
                and any(key[0] in rewrite_types and key not in required for key in calibration_lookup)):
            raise EncodeError(
                "Synchronisation multi-segments : la réécriture sync réelle est requise "
                "(activer sync.rewrite_enabled) ; le décalage du 1er segment seul décalerait tout le fichier."
            )
        next_input_index = int(start_input_index)
        if allow_sync_rewrite and (self._sync_rewrite_enabled or required):
            audio_settings_by_key = {
                (Path(audio.source_path or config.source), int(audio.stream_index), "audio"): audio
                for audio in config.audio_tracks
            }
            rewrite_service = self._sync_rewrite_service(signals)
            adjusted_sources: set[Path] = set()
            work_dir = sync_rewrite_work_dir or config.work_dir or config.source.parent
            for map_key, input_path, input_stream_index in track_assembly.track_mappings:
                source_path, source_stream_index, track_type = map_key
                if track_type not in {"audio", "subtitle"} or track_type not in rewrite_types:
                    continue
                offset_ms = _track_offset_ms_plan(
                    offset_lookup,
                    track_type=track_type,
                    source_path=Path(source_path),
                    stream_index=int(source_stream_index),
                )
                key = (track_type, Path(source_path), int(source_stream_index))
                calibration = calibration_lookup.get(key)
                convert, language, corrections = conversions.get(key, ("", "", ()))
                if key not in required and not self._sync_rewrite_enabled:
                    continue  # réécriture désactivée : seules les conversions OCR et les retouches sont faites
                if key not in required and offset_ms == 0 and calibration is None:
                    continue
                mode = normalized_sync_rewrite_mode(
                    offset_mode_lookup.get((track_type, Path(source_path), int(source_stream_index)), "")
                )
                if key not in required and mode == SYNC_REWRITE_MODE_OFFSET and calibration is None:
                    continue
                codec = ""
                input_path_obj = Path(str(input_path))
                if input_path_obj.exists():
                    codec = self._stream_codec_of(input_path_obj, int(input_stream_index), track_type)
                if not codec and track_type == "subtitle":
                    codec = self._subtitle_codec_of(Path(source_path), int(source_stream_index))
                # Même règle que l'assemblage natif : artefact au format de sortie, alors copié par l'assemblage
                # (un seul encodage avec perte), sinon intermédiaire sans perte, encodé ensuite.
                audio_settings = audio_settings_by_key.get(map_key) if track_type == "audio" else None
                prepared = rewrite_service.maybe_materialize(
                    source_path=input_path,
                    stream_index=int(input_stream_index),
                    track_type=track_type,
                    codec=codec,
                    offset_ms=offset_ms,
                    tmp_dir=Path(work_dir),
                    input_idx=next_input_index,
                    token=sync_rewrite_output_token(source_path, int(source_stream_index), track_type),
                    cancel_cb=(signals._cancel_event.is_set if signals is not None else None),
                    calibration=calibration,
                    convert=convert,
                    language=language,
                    corrections=corrections,
                    edits=subtitle_edits.get(key),
                    **(audio_rewrite_request(audio_settings) if audio_settings is not None else {}),
                )
                if prepared is None:
                    if calibration is not None:
                        raise EncodeError(
                            "Calibration multi-segments non applicable à cette piste "
                            f"({track_type} #{int(source_stream_index)}) : synchronisation interrompue.",
                        )
                    continue
                if prepared.source_timestamp_offset_s and input_path_obj not in adjusted_sources:
                    index = next((i for i, path in enumerate(track_input_paths) if path == input_path),
                                 source_idx.get(input_path_obj))
                    if index is not None:
                        adjust_input_timestamp(cmd, index, prepared.source_timestamp_offset_s)
                if track_type == "audio":
                    adjusted_sources.add(input_path_obj)
                    timestamp_offsets[input_path_obj] = prepared.source_timestamp_offset_s
                cmd.extend(prepared.ffmpeg_input_args())
                rewrite_remap[map_key] = (FinalTrackInput((next_input_index, 0))
                                          if audio_settings is not None and audio_rewrite_is_final(audio_settings)
                                          else (next_input_index, 0))
                offset_lookup.pop((track_type, Path(source_path), int(source_stream_index)), None)
                next_input_index += 1
            made = {(Path(path), int(index)) for path, index, kind in rewrite_remap if kind == "subtitle"}
            unmade = unmade_subtitle_rewrite(conversions, subtitle_edits, made)
            if unmade:
                raise EncodeError(unmade)
            if any(key[2] == "audio" for key in rewrite_remap):
                # La vidéo peut venir d'une autre source qui porte son propre
                # pré-roll audio, même si cet audio n'est pas sélectionné.
                for source, index in source_idx.items():
                    if source not in adjusted_sources:
                        payload = probe_timestamp_payload(
                            source, self._ffprobe_path(),
                            cancel_cb=signals._cancel_event.is_set if signals is not None else None,
                        )
                        timestamp_offsets[source] = preroll_input_offset(payload)
                        adjust_input_timestamp(cmd, index, timestamp_offsets[source])
        elif required and "subtitle" in rewrite_types:
            # Aperçu : sous-titres convertis ou retouchés lus dans l'artefact que le lancement écrira.
            from core.workflows.encode.bluray_p7 import PLANNED_ROOT

            for map_key, _input_path, _input_stream_index in track_assembly.track_mappings:
                source_path, source_stream_index, track_type = map_key
                key = (track_type, Path(source_path), int(source_stream_index))
                if key not in required:
                    continue
                token = sync_rewrite_output_token(source_path, int(source_stream_index), track_type)
                planned = PLANNED_ROOT / f"sync_rewrite_{next_input_index}_{token}.mks"
                cmd.extend(["-i", str(planned)])
                rewrite_remap[map_key] = (next_input_index, 0)
                offset_lookup.pop(key, None)
                next_input_index += 1
        offset_specs = _build_offset_specs_plan(
            config,
            track_mappings=list(track_assembly.track_mappings),
            offset_lookup=offset_lookup,
        )
        _next_input_index, offset_remap = self._append_offset_aux_inputs(
            cmd,
            offset_specs,
            start_input_index=next_input_index,
        )
        # Une piste en mode offset rouvre sa source ; elle doit recevoir la
        # même compensation de pré-roll que l'entrée originale, une seule fois.
        # Avance par recherche : complément d'un format à discontinuités (sonde au lancement seulement).
        sought = [(spec.input_path, spec.input_stream_index, spec.offset_ms) for spec in offset_specs
                  if input_seeks(cmd, offset_remap[spec.map_key][0])]
        seek_corrections = offset_seek_corrections(
            sought, ffmpeg=self._ffmpeg, ffprobe=self._ffprobe_path(),
            cancel_cb=signals._cancel_event.is_set if signals is not None else None,
        ) if allow_sync_rewrite and sought else {}
        adjusted_inputs: set[int] = set()
        for spec in offset_specs:
            index = offset_remap[spec.map_key][0]
            if index not in adjusted_inputs:
                adjust_input_seek(cmd, index, seek_corrections.get(
                    (Path(spec.input_path), int(spec.input_stream_index), int(spec.offset_ms))))
                adjust_input_timestamp(cmd, index, timestamp_offsets.get(Path(spec.input_path), 0.0))
                adjusted_inputs.add(index)
        _ = _next_input_index
        return track_assembly, {**rewrite_remap, **offset_remap}

    def _append_primary_video_map_and_codec(
        self,
        cmd: list[str],
        *,
        plan: _EncodePlan,
        video_map: tuple[int, int],
        offset_remap: dict[tuple[Path, int, str], tuple[int, int]],
        video: VideoEncodeSettings,
        bitrate_kbps: int | None = None,
        include_hdr_meta: bool = True,
    ) -> None:
        cmd.extend(["-map", _video_map_arg_plan(
            video_map,
            offset_remap=offset_remap,
            map_key=plan.video_key,
        )])
        self._append_video_codec_and_hdr_args(
            cmd,
            video,
            bitrate_kbps=bitrate_kbps,
            include_hdr_meta=include_hdr_meta,
        )
        if video.codec == "copy":
            cmd.extend(self._copied_video_tag_args([(plan.video_source, f"0:{int(plan.video_key[1])}")]))

    def _copied_video_tag_args(self, inputs: Sequence[tuple[Path | str, str]]) -> list[str]:
        """Étiquettes des pistes vidéo de sortie, ``(fichier, -map)`` dans l'ordre : ``dvh1`` et ses variantes,
        recopiées telles quelles d'un MP4 / MOV, font échouer le muxer Matroska. Autres fichiers : rien."""
        return _matroska_video_tag_args([
            str(self._stream_info(Path(path), int(mapping.rsplit(":", 1)[1])).get("codec_name") or "")
            if is_streamable_source(Path(path)) else "" for path, mapping in inputs
        ])

    def _append_common_streams_and_metadata(
        self,
        cmd: list[str],
        *,
        config: EncodeConfig,
        source_idx: dict[Path, int],
        all_sources_count: int,
        plan: _EncodePlan,
        metadata_inputs: _MaterializedContainerMetadataPlan,
        offset_remap: dict[tuple[Path, int, str], tuple[int, int]],
        sync_remap: dict[tuple[Path, int, str], tuple[int, int]] | None = None,
        strict_interleave: bool = False,
        subtitle_copy_input_indices: list[int] | None = None,
    ) -> None:
        self._append_stream_maps_and_attachments(
            cmd,
            config,
            source_idx=source_idx,
            subtitle_copy_input_indices=(
                list(range(all_sources_count)) if subtitle_copy_input_indices is None
                else subtitle_copy_input_indices
            ),
            sync_remap=sync_remap,
            offset_remap=offset_remap,
            subtitle_tracks_override=list(plan.resolved_subtitle_tracks),
            force_copy_subtitles_wildcard=(config.copy_subtitles and not plan.subtitles_resolved),
        )
        if strict_interleave:
            self._append_strict_interleave_mux_flags(cmd)
        self._append_container_metadata_args(
            cmd,
            config,
            default_metadata_input_index=0,
            default_chapter_input_index=0,
            chapter_input_index=metadata_inputs.chapter_input_index,
            tag_input_index=metadata_inputs.tag_input_index,
            include_copy_video_stream_passthrough=True,
            plan=plan,
        )

    def _encode_command_builder_callbacks(self) -> _EncodeCommandBuilderCallbacks:
        return _EncodeCommandBuilderCallbacks(
            ffmpeg_bin=self._ffmpeg,
            ffmpeg_progress_args=self._ffmpeg_progress_args,
            ffmpeg_thread_args=self._ffmpeg_thread_args,
            primary_video_settings=self._primary_video_settings,
            build_encode_plan=self._build_encode_plan,
            size_to_bitrate_kbps=self._size_to_bitrate_kbps,
            codec_domain_callbacks=self._codec_domain_callbacks,
            materialize_container_metadata_inputs=self._materialize_container_metadata_inputs,
            resolve_track_assembly_and_offset_remap=self._resolve_track_assembly_and_offset_remap,
            append_primary_video_map_and_codec=self._append_primary_video_map_and_codec,
            append_common_streams_and_metadata=self._append_common_streams_and_metadata,
            strict_interleave=self._strict_interleave,
            append_offset_aux_inputs=self._append_offset_aux_inputs,
            video_track_mapping=self._video_track_mapping,
        )

    def _build_single_pass(
        self,
        config: EncodeConfig,
        *,
        chapter_materialize_dir: Path | None = None,
        plan: _EncodePlan | None = None,
    ) -> list[str]:
        return _build_single_pass_runtime(
            self._encode_command_builder_callbacks(),
            config,
            chapter_materialize_dir=chapter_materialize_dir,
            plan=plan,
        )

    def _build_two_pass(
        self,
        config: EncodeConfig,
        *,
        chapter_materialize_dir: Path | None = None,
        plan: _EncodePlan | None = None,
    ) -> list[list[str]]:
        return _build_two_pass_runtime(
            self._encode_command_builder_callbacks(),
            config,
            chapter_materialize_dir=chapter_materialize_dir,
            plan=plan,
        )

    def _build_runtime_single_pass_with_sync(
        self,
        config: EncodeConfig,
        *,
        chapter_materialize_dir: Path | None = None,
        signals: TaskSignals | None = None,
        plan: _EncodePlan | None = None,
    ) -> list[str]:
        return _build_runtime_single_pass_with_sync_runtime(
            self._encode_command_builder_callbacks(),
            config,
            chapter_materialize_dir=chapter_materialize_dir,
            signals=signals,
            plan=plan,
        )

    def _build_runtime_two_pass_with_sync(
        self,
        config: EncodeConfig,
        *,
        chapter_materialize_dir: Path | None = None,
        signals: TaskSignals | None = None,
        plan: _EncodePlan | None = None,
    ) -> list[list[str]]:
        return _build_runtime_two_pass_with_sync_runtime(
            self._encode_command_builder_callbacks(),
            config,
            chapter_materialize_dir=chapter_materialize_dir,
            signals=signals,
            plan=plan,
        )

    # ------------------------------------------------------------------
    # Arguments par codec
    # ------------------------------------------------------------------

    def _codec_domain_callbacks(self) -> _EncodeCodecDomainCallbacks:
        return _EncodeCodecDomainCallbacks(
            platform=sys.platform,
            vaapi_device=self._vaapi_device(),
            qsv_device=self._qsv_device(),
            amf_device=self._amf_device(),
            nvenc_device=self._nvenc_device(),
            depth_conversion_filters=self.__dict__.get("_depth_filters_cache", {}).get(self._ffmpeg, frozenset()),
            x265_frame_threads=self.__dict__.get("_x265_frame_threads", 0),
        )

    def set_vulkan_capability(self, ffmpeg_bin: str, capability: _VulkanCapability) -> None:
        """Capacité Vulkan détectée au lancement de l'application (tableau de bord) pour ce FFmpeg."""
        self.__dict__.setdefault("_vulkan_cache", {})[str(ffmpeg_bin)] = capability

    def vulkan_capability(self) -> _VulkanCapability:
        """Capacité Vulkan du FFmpeg utilisé : injectée par l'interface, sinon sondée une fois (≈ 1 s, bloquant)."""
        cache: dict[str, _VulkanCapability] = self.__dict__.setdefault("_vulkan_cache", {})
        ffmpeg = self._ffmpeg
        if ffmpeg not in cache:
            with _VULKAN_PROBE_LOCK:
                if ffmpeg not in cache:
                    cache.setdefault(ffmpeg, _detect_vulkan(ffmpeg))
        return cache[ffmpeg]

    def needs_vulkan_probe(self, config: EncodeConfig) -> bool:
        """La validation de cette configuration lancerait la sonde Vulkan (à faire hors du fil de l'interface)."""
        return self._ffmpeg not in self.__dict__.get("_vulkan_cache", {}) and any(
            video.codec != "copy" and video.filters.nlmeans_enabled and not video.filters.nlmeans_on_cpu()
            for video in self._video_tracks(config)
        )

    def _depth_conversion_filters(self) -> frozenset[str]:
        """Filtres GPU compilés ; un binaire sans ces filtres utilise le chemin logiciel."""
        cached = self.__dict__.setdefault("_depth_filters_cache", {})
        if self._ffmpeg not in cached:
            try:
                proc = subprocess.run(
                    [self._ffmpeg, "-hide_banner", "-filters"], capture_output=True,
                    check=False, timeout=10, **subprocess_text_kwargs(),
                )
                output = proc.stdout or ""
                cached[self._ffmpeg] = frozenset(
                    name for name in ("scale_cuda", "scale_vaapi")
                    if re.search(rf"\b{name}\b", output)
                )
            except (OSError, subprocess.TimeoutExpired):
                cached[self._ffmpeg] = frozenset()
        return cached[self._ffmpeg]

    @staticmethod
    def _is_h264_codec(codec: str) -> bool:
        return is_h264_video_codec(codec)

    def _nvenc_device_args(self) -> list[str]:
        if sys.platform != "win32":
            return []
        nvenc_device = self._nvenc_device()
        if not nvenc_device:
            return []
        return ["-gpu", nvenc_device]

    @staticmethod
    def _vaapi_device() -> str | None:
        """Retourne le render node Linux ciblé pour VAAPI, ou None."""
        return select_linux_hwaccel_device("hevc_vaapi")

    def _qsv_device(self) -> str | None:
        """Retourne le device ciblé pour QSV selon l'OS, ou None."""
        if sys.platform == "win32":
            return select_windows_hwaccel_device("hevc_qsv", ffmpeg_bin=self._ffmpeg)
        return select_linux_hwaccel_device("hevc_qsv")

    def _amf_device(self) -> str | None:
        if sys.platform != "win32":
            return None
        return select_windows_hwaccel_device("hevc_amf", ffmpeg_bin=self._ffmpeg)

    def _nvenc_device(self) -> str | None:
        if sys.platform != "win32":
            return None
        return select_windows_hwaccel_device("hevc_nvenc", ffmpeg_bin=self._ffmpeg)

    def _video_preparation_policy_service(self) -> _VideoPreparationPolicyService:
        return _VideoPreparationPolicyService(
            _VideoPreparationPolicyCallbacks(
                vaapi_device=self._vaapi_device,
                ffmpeg_thread_count=lambda: (
                    self._ffmpeg_threads
                    if self._ffmpeg_threads > 0
                    else _default_ffmpeg_thread_count()
                ),
                ram_buffer_threshold_pct=self._ram_buffer_threshold_pct,
                total_ram_bytes=EncodeWorkflow._total_ram_bytes,
            )
        )

    def _video_resource_policy(self) -> _VideoPreparationResourcePolicy:
        return self._video_preparation_policy_service().resource_policy()

    def _video_encode_resource_key(self, video: VideoEncodeSettings) -> str:
        return self._video_preparation_policy_service().video_encode_resource_key(video)

    def _parallel_video_min_available_ram_bytes(self) -> int:
        return self._video_preparation_policy_service().parallel_video_min_available_ram_bytes()

    def _video_prep_estimated_ram_bytes(self, spec: _VideoTrackPrepSpec) -> int:
        return self._video_preparation_policy_service().video_prep_estimated_ram_bytes(spec)

    # ------------------------------------------------------------------
    # Commandes spécialisées pour _run_with_metadata_inject
    # ------------------------------------------------------------------

    @staticmethod
    def _offset_input_args(offset_ms: int) -> list[str]:
        if offset_ms == 0:
            return []
        if offset_ms > 0:
            return ["-itsoffset", f"{offset_ms / 1000.0:.3f}"]
        return ["-ss", f"{abs(offset_ms) / 1000.0:.3f}"]

    def _size_to_bitrate_kbps_for_video(self, config: EncodeConfig, video: VideoEncodeSettings) -> int:
        """Débit (kbps) d'une piste vidéo encodée pour tenir la taille cible du fichier."""
        shares = self._size_budget(config).video_shares_bps
        for candidate, share in shares:
            if candidate is video:
                return max(1, int(share / 1000))
        key = (video.track_entry_id, video.source_path, video.stream_index)
        for candidate, share in shares:
            if (candidate.track_entry_id, candidate.source_path, candidate.stream_index) == key:
                return max(1, int(share / 1000))
        return self._size_to_bitrate_kbps(config)

    @staticmethod
    def _two_pass_log_prefix(work_dir: Path, token: str) -> Path:
        return _TwoPassLogCleanupService.log_prefix(work_dir, token)

    def _video_only_command_builder(self) -> _VideoOnlyCommandBuilder:
        return _VideoOnlyCommandBuilder(
            _VideoOnlyCommandBuilderCallbacks(
                ffmpeg_bin=self._ffmpeg,
                ffmpeg_progress_args=self._ffmpeg_progress_args,
                ffmpeg_thread_args=self._ffmpeg_thread_args,
                offset_input_args=self._offset_input_args,
                codec_domain_callbacks=self._codec_domain_callbacks,
                primary_video_settings=self._primary_video_settings,
                video_source_path=self._video_source_path,
                video_stream_from_settings=self._video_stream_from_settings,
                size_to_bitrate_kbps=self._size_to_bitrate_kbps,
                size_to_bitrate_kbps_for_video=self._size_to_bitrate_kbps_for_video,
                rife_bin=self._rife_bin,
                interpolation_source=self._interpolation_source,
                rife_trt_args=self._rife_trt_args,
                probe_cancel_event=lambda: self._probe_cancel_event,
            )
        )

    def _interpolation_source(self, video: VideoEncodeSettings, source: Path) -> _InterpolationSource:
        """Couleur, départ et régularité de cadence du flux vidéo à interpoler."""
        payload = self._ffprobe_streams_payload(source) or {}
        stream_index = self._video_stream_from_settings(video)
        stream = next(
            (
                item for item in self._ffprobe_stream_dicts(payload)
                if int(str(item.get("index", -1))) == stream_index
            ),
            {},
        )
        fmt = payload.get("format")
        info = _interpolation_source_from_probe(
            stream,
            format_start_time=fmt.get("start_time") if isinstance(fmt, dict) else None,
            tonemap_to_sdr=bool(video.tonemap_to_sdr),
            p5_to_hdr10=bool(video.p5_to_hdr10),
        )
        if not info.is_vfr and self._stream_is_vfr(source, stream_index):
            rate = str(stream.get("r_frame_rate") or stream.get("avg_frame_rate") or "")
            info = dataclasses.replace(info, is_vfr=True, cfr_rate=rate)
        if info.cfr_rate and _outputs_dynamic_hdr(video):
            # DoVi / HDR10+ sont indexés par trame décodée : aucune trame ne doit
            # être ajoutée ou retirée, la normalisation CFR est désactivée.
            info = dataclasses.replace(info, cfr_rate="")
        return info

    def _build_video_track_base_cmd(
        self,
        *,
        video: VideoEncodeSettings,
        source: Path,
        stream_index: int,
        offset_ms: int = 0,
        thread_count: int | None = None,
    ) -> list[str]:
        return self._video_only_command_builder().build_video_track_base_cmd(
            video=video,
            source=source,
            stream_index=stream_index,
            offset_ms=offset_ms,
            thread_count=thread_count,
        )

    def _append_video_codec_and_hdr_args(
        self,
        cmd: list[str],
        video: VideoEncodeSettings,
        *,
        bitrate_kbps: int | None = None,
        include_hdr_meta: bool = True,
    ) -> None:
        self._video_only_command_builder().append_video_codec_and_hdr_args(
            cmd,
            video,
            bitrate_kbps=bitrate_kbps,
            include_hdr_meta=include_hdr_meta,
        )

    def _build_multi_video_track_encode_commands(
        self,
        config: EncodeConfig,
        video: VideoEncodeSettings,
        source: Path,
        output_path: Path,
        *,
        offset_ms: int = 0,
        passlog_prefix: Path | None = None,
        thread_count: int | None = None,
        for_preview: bool = False,
    ) -> list[list[str]]:
        return self._video_only_command_builder().build_multi_video_track_encode_commands(
            config,
            video,
            source,
            output_path,
            offset_ms=offset_ms,
            passlog_prefix=passlog_prefix,
            thread_count=thread_count,
            for_preview=for_preview,
        )

    def _build_video_only_cmd(self, config: EncodeConfig, output_hevc: Path) -> list[str]:
        return self._video_only_command_builder().build_video_only_cmd(config, output_hevc)

    def _build_video_only_cmd_for_track(
        self,
        config: EncodeConfig,
        video: VideoEncodeSettings,
        source: Path,
        output_hevc: Path,
        *,
        offset_ms: int = 0,
        thread_count: int | None = None,
    ) -> list[str]:
        return self._video_only_command_builder().build_video_only_cmd_for_track(
            config,
            video,
            source,
            output_hevc,
            offset_ms=offset_ms,
            thread_count=thread_count,
        )

    def _build_video_only_mkv_commands(
        self,
        config: EncodeConfig,
        video: VideoEncodeSettings,
        source: Path,
        output_mkv: Path,
        *,
        offset_ms: int = 0,
        passlog_prefix: Path | None = None,
        thread_count: int | None = None,
    ) -> list[list[str]]:
        return self._video_only_command_builder().build_video_only_mkv_commands(
            config,
            video,
            source,
            output_mkv,
            offset_ms=offset_ms,
            passlog_prefix=passlog_prefix,
            thread_count=thread_count,
        )

    def _build_video_only_two_pass(
        self, config: EncodeConfig, output_hevc: Path
    ) -> list[list[str]]:
        return self._video_only_command_builder().build_video_only_two_pass(config, output_hevc)

    def _build_video_only_two_pass_for_track(
        self,
        config: EncodeConfig,
        video: VideoEncodeSettings,
        source: Path,
        output_hevc: Path,
        *,
        offset_ms: int = 0,
        passlog_prefix: Path | None = None,
        thread_count: int | None = None,
        bitrate_kbps: int | None = None,
    ) -> list[list[str]]:
        return self._video_only_command_builder().build_video_only_two_pass_for_track(
            config,
            video,
            source,
            output_hevc,
            offset_ms=offset_ms,
            passlog_prefix=passlog_prefix,
            thread_count=thread_count,
            bitrate_kbps=bitrate_kbps,
        )

    def _size_to_bitrate_kbps(self, config: EncodeConfig) -> int:
        """Débit (kbps) de la piste vidéo principale pour tenir la taille cible du fichier."""
        budget = self._size_budget(config)
        primary = self._primary_video_settings(config)
        for candidate, share in budget.video_shares_bps:
            if candidate is primary:
                return max(1, int(share / 1000))
        return max(1, int(budget.video_bps / 1000))

    def _size_budget_probes(self) -> SizeBudgetProbes:
        """Sondes de flux du budget de taille (FFprobe configuré, payload en cache)."""
        return SizeBudgetProbes(
            video_tracks=self._video_tracks,
            primary_video=self._primary_video_settings,
            video_source=self._video_source_from_settings,
            video_stream=self._video_stream_from_settings,
            stream_info=self._stream_info,
            subtitle_streams=lambda source: [
                index
                for stream in self._ffprobe_stream_dicts(self._ffprobe_streams_payload(Path(source)) or {})
                if stream.get("codec_type") == "subtitle" and isinstance(index := stream.get("index"), int)
            ],
        )

    def _size_budget(self, config: EncodeConfig) -> SizeBudget:
        """Répartition de la taille cible du fichier (voir :mod:`planning.size_budget`)."""
        return _compute_size_budget(config, self._size_budget_probes())

    def _stream_info(self, source: Path, stream_index: int) -> dict[str, object]:
        payload = self._ffprobe_streams_payload(Path(source)) or {}
        return next(
            (stream for stream in self._ffprobe_stream_dicts(payload) if stream.get("index") == stream_index),
            {},
        )

    def _stream_duration_s(self, source: Path, stream_index: int, fallback: float) -> float:
        """Durée du flux (ffprobe ou tag Matroska), sinon durée de référence du job."""
        return _stream_duration_from_info(self._stream_info(source, stream_index), fallback)

    def _stream_bitrate_bps(self, source: Path, stream_index: int) -> float:
        """Débit d'un flux source : ``bit_rate`` ffprobe, sinon statistiques Matroska (BPS)."""
        return _stream_bitrate_from_info(self._stream_info(source, stream_index))

    def _stream_pixel_rate(self, source: Path, stream_index: int) -> float:
        """Poids d'une piste vidéo dans la répartition : largeur × hauteur × cadence."""
        return _stream_pixel_rate_from_info(self._stream_info(source, stream_index))

    def size_target_errors(self, config: EncodeConfig) -> list[str]:
        """Taille cible invalide, contradictoire ou inatteignable (débits mesurés seuls)."""
        return _size_target_errors(config, self._size_budget_probes())

    def size_target_warnings(self, config: EncodeConfig) -> list[str]:
        """Postes estimés ou inconnus et débits vidéo très bas."""
        return _size_target_warnings(config, self._size_budget_probes())

    # ------------------------------------------------------------------
    # Helpers RAM / buffer — cross-platform (Linux · macOS · Windows)
    # ------------------------------------------------------------------

    _total_ram_bytes      = staticmethod(_ram_buffer_module.total_ram_bytes)
    _available_ram_bytes  = staticmethod(_ram_buffer_module.available_ram_bytes)
    _macos_available_ram  = staticmethod(_ram_buffer_module.macos_available_ram)

    # ------------------------------------------------------------------
    # Aperçu lisible
    # ------------------------------------------------------------------

    def preview_command(self, config: EncodeConfig) -> str:
        # Préparation « à blanc » : mêmes décisions que le lancement (V38).
        # Playlists P7 lues dans leur artefact prévu : même plan qu'au lancement, aucune lecture ``bluray:`` annoncée.
        config = self._with_inspected_p7(config)
        if self._raw_copies(config):
            # Profil Dolby Vision lu dans le flux, tant qu'il est là : le MKV prévu n'existe pas.
            config = self._with_planned_raw_copies(self.resolve_dovi_sources(config))
        from core.workflows.encode.line_aliases import planned_alias

        config = self._preparation_runner().dry_run(self._with_split_lines(config, planned_alias))
        mux_decision = self.select_mux_backend(config)
        commands = self._backend_for_config(config).build_preview(
            config,
            ctx=self._backend_context(plan=self._build_encode_plan(config)),
        )
        if len(commands) <= 1:
            command_text = _format_preview_command_plan(commands[0]) if commands else ""
        else:
            command_text = _format_preview_commands_plan(commands)
        header = [
            f"Muxage final Matroska : {mux_decision.selected} "
            f"(demandé : {mux_decision.requested})",
        ]
        if mux_decision.selected == "native":
            header.append(
                "Assemblage final interne ; les commandes ci-dessous préparent "
                "les artefacts ou servent de référence."
            )
        primary = self._primary_video_settings(config)
        from core.fel.preparation import requested as fel_requested
        for index, candidate in enumerate(self._video_tracks(config), start=1):
            if fel_requested(candidate):
                header.append(
                    f"Piste vidéo #{index} : reconstruction FEL interne par mvo-fel → pipe NUT RGB PQ, "
                    "avant filtres et encodage ; FEL et disponibilité du moteur confirmés au lancement. "
                    "Les commandes source ci-dessous décrivent le parcours BL de repli ; "
                    "le producteur natif n'est pas une commande shell."
                )
        if _is_nvencc_codec_runtime(primary.codec) and primary.has_video_transform():
            # V18b : moteur réel des filtres et conversions couleur.
            try:
                piped = _nvencc_needs_ffmpeg_pipe(self._resolve_nvencc_input_routing(config))
            except EncodeError:
                piped = None
            if piped is not None:
                header.append(
                    "Filtres et conversions couleur : "
                    + ("FFmpeg (pipe y4m vers NVEncC)." if piped else "NVEncC (natifs).")
                )
        rewritten = len(subtitle_conversion_lookup(config).keys() | subtitle_edits_lookup(config).keys())
        if rewritten:
            header.append(f"Sous-titres convertis par OCR ou retouchés : {rewritten} ; écrits au lancement, synchro "
                          "comprise, puis lus à la place de leur piste.")
        for index, video in enumerate(self._video_tracks(config), start=1):
            if (
                video.p5_to_hdr10 and video.inject_hdr_meta and not video.tonemap_to_sdr
                and (not video.master_display.strip() or not video.max_cll.strip())
            ):
                header.append(
                    f"Piste vidéo #{index} : HDR10 statique estimé au lancement depuis le RPU "
                    "Dolby Vision (P5), absent de cet aperçu."
                )
            if _generates_hdr10plus(video):
                header.append(
                    f"Piste vidéo #{index} : HDR10+ généré au lancement depuis le Dolby Vision ("
                    + ("image FEL reconstruite" if fel_requested(video) else
                       "mesure de chaque image par mvo-fel, sinon estimation depuis le L1 du RPU")
                    + ", plans du RPU) puis "
                    + ("transmis à NVEncC (--dhdr10-info)" if _is_nvencc_codec_runtime(video.codec)
                       else "injecté par hdr10plus_tool")
                    + " ; remplace le HDR10+ de la source ; absent de cet aperçu."
                )
            if _restore_measures_light_levels(video):
                header.append(
                    f"Piste vidéo #{index} : MaxCLL/MaxFALL mesurés pendant l'encodage sur {engine_image_label(video)} "
                    "(statistiques du moteur) puis écrits après ; ceux de la source restent si l'écart se limite "
                    "à des pixels isolés ; absent de cet aperçu."
                )
        # Commentaires du shell cible (REM sous cmd.exe) : l'aperçu se colle tel quel.
        return "\n".join((*(_preview_comment(line) for line in header), command_text))

    def run_preview(self, config: EncodeConfig, request: EncodePreviewRequest) -> TaskSignals:
        """Génère une preview réelle image ou vidéo dans un thread secondaire."""
        signals = TaskSignals()
        executor = ThreadPoolExecutor(max_workers=1)
        active_inner: dict[str, TaskSignals | None] = {"signals": None}
        original_cancel = signals.cancel

        def _cancel() -> None:
            original_cancel()
            inner = active_inner.get("signals")
            if inner is not None and inner is not signals:
                inner.cancel()

        signals.cancel = _cancel  # type: ignore[method-assign]

        def _task() -> None:
            try:
                result = self._run_preview_sync(
                    config,
                    request,
                    signals,
                    active_inner=active_inner,
                )
                signals.finished.emit(result.to_json())
            except TaskCancelledError:
                signals.cancelled.emit()
            except Exception as exc:
                signals.failed.emit(str(exc), exc)

        signals.watch_future(executor.submit(_task))
        executor.shutdown(wait=False)
        return signals

    def _run_preview_sync(
        self,
        config: EncodeConfig,
        request: EncodePreviewRequest,
        signals: TaskSignals,
        *,
        active_inner: dict[str, TaskSignals | None] | None = None,
    ) -> EncodePreviewResult:
        if request.normalized_mode() == EncodePreviewMode.IMAGE:
            return self._run_image_preview_sync(config, request, signals, active_inner=active_inner)
        return self._run_video_preview_sync(
            config,
            request,
            signals,
            active_inner=active_inner,
        )

    @staticmethod
    def _scale_pct(lo: int, hi: int, inner_pct: int) -> int:
        bounded = max(0, min(100, int(inner_pct)))
        return int(lo + (hi - lo) * bounded / 100)

    def _run_image_preview_sync(
        self,
        config: EncodeConfig,
        request: EncodePreviewRequest,
        signals: TaskSignals,
        *,
        active_inner: dict[str, TaskSignals | None] | None = None,
    ) -> EncodePreviewResult:
        """Image de la sortie : court extrait encodé avec les réglages du job, image livrée à l'instant demandé.

        ``t_req`` est relatif au début de la source (sémantique de ``-ss``), tiré au hasard sur demande. Le segment
        est copié depuis l'image clé décodable ≤ ``t_req`` (préambule RASL retiré avec ses RPU / EL), encodé comme
        la sortie (filtres, redimensionnement, DV / HDR10+, FEL, MVO-R2, interpolation) ; l'image livrée est la
        première du clip dont l'instant réel est ≥ ``t_req`` (PTS mesurés, jamais un rang déduit d'une cadence).
        """
        preview_dir = self._preview_output_dir(config)
        preview_dir.mkdir(parents=True, exist_ok=True)
        source_video = self._primary_video_settings(config)
        source_path = self._video_source_from_settings(config, source_video)
        source_stream = self._video_stream_from_settings(source_video)
        duration = max(0.0, float(config.duration_s or 0.0))
        signals.progress_pct.emit(0)
        if request.random_scene:
            low = min(PREVIEW_FRAME_MIN_OFFSET_S, duration / 2) if duration else 0.0
            high = max(low, duration - PREVIEW_FRAME_TAIL_OFFSET_S) if duration else low
            t_req = random.uniform(low, high)
        else:
            t_req = max(0.0, float(request.timecode_s or 0.0))
        warning = ""
        if duration and t_req > duration:
            warning = f"Instant {self._seconds_label(t_req)} au-delà de la durée de la source : dernière image livrée."
            t_req = duration
        # Image clé de découpe et première image réelle ≥ t_req : l'extrait va jusqu'à elle, quelle que soit la
        # cadence (1 i/s, VFR).
        keyframe, target_frame, next_key = self._preview_cut_points(source_path, source_stream, t_req, signals)
        reach = float(target_frame) if target_frame is not None else t_req
        signals.progress.emit(
            f"Aperçu image à {self._seconds_label(t_req)} (image clé à {self._seconds_label(float(keyframe))})…")
        token = self._preview_token(config)
        source_segment = preview_dir / f"{token}_source.mkv"
        encoded_clip = preview_dir / f"{token}.mkv"
        image_path = preview_dir / f"{token}_01.png"
        margin = _PREVIEW_IMAGE_MARGIN_S
        try:
            # Jusqu'à l'image clé suivante (incluse, ses RASL éventuelles avec elle) : toutes les images du GOP de la
            # cible, quel que soit l'ordre de décodage ; sinon (fin de la source) marge après la cible.
            span = (float(next_key) - float(keyframe)) + margin if next_key is not None else (reach - float(keyframe)) + margin
            layers = self._preview_bluray_layers(source_path, source_stream, source_video, signals)
            segment_start = self._cut_preview_segment(
                source_path, source_segment, stream_index=source_stream, keyframe_s=keyframe,
                duration_s=span, signals=signals, layers=layers,
            )
            signals.progress_pct.emit(15)
            self._encode_preview_segment(self._with_bluray_el_type(config, layers), source_segment, encoded_clip,
                                         max(_PREVIEW_IMAGE_MARGIN_S, (reach - segment_start) + margin),
                                         signals, active_inner=active_inner)
            signals.progress_pct.emit(80)
            frames = self._preview_clip_frame_times(encoded_clip, signals)
            if not frames:
                raise EncodeError("Aperçu : aucune image dans l'extrait encodé.")
            target = t_req - segment_start
            rank = next((index for index, time_s in enumerate(frames) if time_s >= target - _PREVIEW_PTS_TOLERANCE_S),
                        None)
            if rank is None:
                rank = len(frames) - 1
                warning = warning or "Instant au-delà de la dernière image de l'extrait encodé : dernière image livrée."
            hdr_kind = self._encoded_preview_hdr_kind(encoded_clip, source_video, source_path, source_stream)
            self._check_cancelled(signals)
            self._runner._run_cmd(
                self._build_preview_frame_by_rank_cmd(encoded_clip, image_path, rank, hdr_kind),
                cwd=preview_dir, label="ffmpeg-preview-image", progress_cb=lambda line: signals.progress.emit(line),
                progress_pct_cb=lambda _pct: None, signals=signals,
            )
            self._check_cancelled(signals)
            if not image_path.exists():
                raise EncodeError("Aucune image preview n'a pu être générée.")
        except BaseException:
            self._remove_preview_temp(image_path)
            raise
        finally:
            self._remove_preview_temp(source_segment)
            self._remove_preview_temp(encoded_clip)
        signals.progress_pct.emit(100)
        scene_time_s = segment_start + frames[rank]
        capture = EncodePreviewCapture(image_path=image_path, scene_time_s=scene_time_s,
                                       label=self._seconds_label(scene_time_s))
        return EncodePreviewResult(mode=EncodePreviewMode.IMAGE.value, captures=(capture,), warning=warning)

    def _run_video_preview_sync(
        self,
        config: EncodeConfig,
        request: EncodePreviewRequest,
        signals: TaskSignals,
        *,
        active_inner: dict[str, TaskSignals | None] | None = None,
    ) -> EncodePreviewResult:
        clip_duration = request.normalized_duration_s()
        preview_dir = self._preview_output_dir(config)
        preview_dir.mkdir(parents=True, exist_ok=True)

        source_video = self._primary_video_settings(config)
        source_path = self._video_source_from_settings(config, source_video)
        source_stream = self._video_stream_from_settings(source_video)
        prefer_dv, prefer_hdr10plus = self._preview_dynamic_hdr_preferences(
            source_path,
            source_video,
        )
        requested_time = float(request.timecode_s or 0.0)
        force_random = bool(request.random_scene) or requested_time <= 0.0
        signals.progress_pct.emit(0)
        scene = self._hdr_metadata_service.select_preview_scene(
            source_path,
            stream_index=source_stream,
            requested_time_s=requested_time,
            preview_duration_s=clip_duration,
            source_duration_s=config.duration_s,
            random_scene=force_random,
            prefer_dovi=prefer_dv,
            prefer_hdr10plus=prefer_hdr10plus,
            progress_cb=lambda line: signals.progress.emit(line),
            progress_pct_cb=lambda pct: signals.progress_pct.emit(self._scale_pct(0, 10, pct)),
        )
        signals.progress_pct.emit(10)
        if scene.reason:
            message = (
                f"Scène preview : {self._seconds_label(scene.requested_time_s)}"
                f" -> {self._seconds_label(scene.scene_time_s)} ({scene.reason})"
            )
            if scene.warning:
                message += f" — {scene.warning}"
            signals.progress.emit(message)

        token = self._preview_token(config)
        source_segment = preview_dir / f"{token}_source.mkv"
        encoded_clip = preview_dir / f"{token}.mkv"
        # Segment copié depuis l'image clé décodable ≤ scène (son instant exact est le début réel du segment,
        # vignettes datées depuis lui) ; préambule RASL retiré avec ses métadonnées.
        keyframe = self._preview_keyframe_at_or_before(source_path, source_stream, scene.scene_time_s, signals)
        if abs(float(keyframe) - scene.scene_time_s) > 0.0005:
            signals.progress.emit(
                f"Début réel du segment preview : {self._seconds_label(float(keyframe))} "
                f"(image clé avant {self._seconds_label(scene.scene_time_s)})"
            )
        signals.progress.emit("Préparation du segment source preview…")
        try:
            layers = self._preview_bluray_layers(source_path, source_stream, source_video, signals)
            segment_start = self._cut_preview_segment(source_path, source_segment, stream_index=source_stream,
                                                      keyframe_s=keyframe, duration_s=clip_duration, signals=signals,
                                                      layers=layers)
            signals.progress_pct.emit(15)
            self._encode_preview_segment(self._with_bluray_el_type(config, layers), source_segment, encoded_clip,
                                         clip_duration, signals,
                                         active_inner=active_inner)
        except BaseException:
            self._remove_preview_temp(encoded_clip)
            raise
        finally:
            self._remove_preview_temp(source_segment)

        signals.progress_pct.emit(80)
        encoded_hdr_kind = self._encoded_preview_hdr_kind(encoded_clip, source_video, source_path, source_stream)
        thumbnails: list[EncodePreviewCapture] = []
        thumb_count = PREVIEW_VIDEO_THUMBNAIL_COUNT
        for idx in range(thumb_count):
            self._check_cancelled(signals)
            thumb_time = clip_duration * (idx + 0.5) / thumb_count
            thumb_path = preview_dir / f"{token}_thumb_{idx + 1:02d}.png"
            signals.progress.emit(f"Vignette {idx + 1}/{thumb_count} à +{thumb_time:.2f}s…")
            extract_cmd = self._build_preview_image_extract_from_source_cmd(
                encoded_clip,
                thumb_path,
                scene_time_s=thumb_time,
                stream_index=0,
                hdr_kind=encoded_hdr_kind,
            )
            self._runner._run_cmd(
                extract_cmd,
                cwd=preview_dir,
                label=f"ffmpeg-preview-thumb-{idx + 1:02d}",
                progress_cb=lambda line: signals.progress.emit(line),
                progress_pct_cb=lambda _pct: None,
                signals=signals,
            )
            if thumb_path.exists():
                thumbnails.append(EncodePreviewCapture(
                    image_path=thumb_path,
                    scene_time_s=segment_start + thumb_time,
                    label=f"+{thumb_time:.1f}s",
                ))
            signals.progress_pct.emit(self._scale_pct(80, 100, int((idx + 1) * 100 / thumb_count)))

        signals.progress_pct.emit(100)

        return EncodePreviewResult(
            mode=EncodePreviewMode.VIDEO.value,
            captures=tuple(thumbnails),
            video_path=encoded_clip,
            warning=scene.warning,
        )

    def _encode_preview_segment(
        self,
        config: EncodeConfig,
        source_segment: Path,
        encoded_clip: Path,
        clip_duration_s: float,
        signals: TaskSignals,
        *,
        active_inner: dict[str, TaskSignals | None] | None = None,
    ) -> None:
        """Encode le segment source avec les réglages du job (aperçus image et vidéo) ; annulable via ``active_inner``."""
        preview_config = self._preview_encode_config(
            config,
            source_segment=source_segment,
            output=encoded_clip,
            clip_duration_s=clip_duration_s,
        )
        errors = self.validate(preview_config)
        if errors:
            raise EncodeError("\n".join(errors))

        signals.progress.emit("Encodage du segment preview avec les paramètres courants…")
        encode_signals = TaskSignals()
        encode_failed: list[tuple[str, object]] = []
        encode_cancelled: list[bool] = []
        _connect_direct(encode_signals.progress, signals.progress.emit)
        _connect_direct(
            encode_signals.progress_pct,
            lambda pct: signals.progress_pct.emit(self._scale_pct(15, 80, pct)),
        )
        _connect_direct(
            encode_signals.failed,
            lambda message, exc: encode_failed.append((str(message), exc)),
        )
        _connect_direct(
            encode_signals.cancelled,
            lambda: encode_cancelled.append(True),
        )
        if active_inner is not None:
            active_inner["signals"] = encode_signals
        signals.link_workers(encode_signals)
        leases = self._engine_leases(preview_config)  # moteur loué pendant l'aperçu réel, comme à l'encodage
        try:
            self._run_with_preparation(preview_config, validate=False, prep_signals=encode_signals)
        finally:
            for lease in leases:
                lease.release()
            if active_inner is not None:
                active_inner["signals"] = None
        self._check_cancelled(signals)
        if encode_cancelled:
            raise TaskCancelledError()
        if encode_failed:
            message, exc = encode_failed[-1]
            if isinstance(exc, Exception):
                raise EncodeError(message) from exc
            raise EncodeError(message)
        if not encoded_clip.exists():
            raise EncodeError("La génération du segment preview a échoué.")

    def _encoded_preview_hdr_kind(self, encoded_clip: Path, source_video: VideoEncodeSettings, source_path: Path,
                                  source_stream: int) -> str:
        """Transfert HDR du clip encodé (tone mapping de l'affichage), sinon celui de la source s'il est conservé."""
        kind = self._hdr_metadata_service.source_hdr_transfer(encoded_clip)
        if not kind and not bool(getattr(source_video, "tonemap_to_sdr", False)):
            # Probe may miss the bitstream metadata when container lacks it; fall back
            # to the source's HDR signature since the encoder preserved the dynamic range.
            kind = self._hdr_metadata_service.source_hdr_transfer(source_path, source_stream)
        return kind

    def _preview_probe(self, cmd: list[str], signals: TaskSignals | None, *, timeout: float = 120.0) -> str:
        """Sonde de l'aperçu, bornée et tuée par l'annulation de l'aperçu."""
        from core.subprocess_utils import ProbeCancelledError, run_probe

        try:
            result = run_probe(cmd, timeout=timeout, cancel_event=getattr(signals, "_cancel_event", None))
        except ProbeCancelledError:
            raise TaskCancelledError() from None
        except (OSError, subprocess.SubprocessError) as exc:
            raise EncodeError(f"Sonde de l'aperçu impossible : {exc}") from exc
        if result.returncode != 0:
            raise EncodeError(f"Sonde de l'aperçu en échec : {(result.stderr or '').strip()[-300:]}")
        return result.stdout or ""

    def _preview_keyframe_at_or_before(self, source: Path, stream_index: int, time_s: float,
                                       signals: TaskSignals | None) -> Fraction:
        """Instant exact (relatif au début de la source, base de temps du flux) de l'image clé ≤ ``time_s``."""
        return self._preview_cut_points(source, stream_index, time_s, signals)[0]

    def _preview_cut_points(self, source: Path, stream_index: int, time_s: float,
                            signals: TaskSignals | None) -> tuple[Fraction, Fraction | None, Fraction | None]:
        """(image clé de découpe ≤ ``time_s``, première image ≥ ``time_s``, image clé suivante), instants relatifs au
        début de la source, dans la base de temps du flux.

        Les paquets sont lus dans l'ordre de décodage, par nombre (``début%+#N``), jusqu'à l'image clé qui suit la
        cible : toute image décodée avant une image clé est affichée avant ses images de tête, la cible est alors
        définitive quelle que soit la cadence (basse, VFR, images B). Le nombre lu double tant qu'elle manque ; moins
        de paquets rendus que demandés = fin du flux constatée (image clé suivante : None). Jamais d'intervalle sans
        fin (« début% ») : FFprobe y lit des champs de fin non initialisés et rend parfois zéro paquet, code 0.
        """
        payload = json.loads(self._preview_probe(
            [self._ffprobe_path(), "-v", "error", "-select_streams", str(int(stream_index)), "-show_entries",
             "format=start_time:stream=avg_frame_rate,r_frame_rate", "-of", "json", *ffprobe_input_args(source)],
            signals, timeout=30.0) or "{}")
        origin = self._fraction_or_none((payload.get("format") or {}).get("start_time")) or Fraction(0)
        stream = (payload.get("streams") or [{}])[0]
        # Cadence déclarée : estimation du nombre de paquets de la première lecture (corrigée ensuite par doublement).
        rate = next((value for value in (self._fraction_or_none(stream.get(key))
                                         for key in ("avg_frame_rate", "r_frame_rate")) if value), Fraction(1))
        limit = Fraction(time_s).limit_denominator(10**6)
        tolerance = Fraction(1, 10**6)
        low = max(Fraction(0), limit - _PREVIEW_PROBE_WINDOW_S)

        def covering_count() -> int:
            """Paquets attendus de ``low`` à la fenêtre après l'instant demandé."""
            return max(1, math.ceil(rate * (limit - low + _PREVIEW_PROBE_WINDOW_S)))

        count = covering_count()
        while True:
            payload = json.loads(self._preview_probe(
                [self._ffprobe_path(), "-v", "error", "-select_streams", str(int(stream_index)), "-read_intervals",
                 f"{float(origin + low):.6f}%+#{count}", "-show_entries", "packet=pts,flags:stream=time_base",
                 "-of", "json", *ffprobe_input_args(source)], signals, timeout=600.0) or "{}")
            raw = payload.get("packets") or []
            exhausted = len(raw) < count
            base = self._fraction_or_none((payload.get("streams") or [{}])[0].get("time_base")) or Fraction(1, 1000)
            packets = [(Fraction(int(packet["pts"])) * base - origin, "K" in str(packet.get("flags") or ""))
                       for packet in raw if str(packet.get("pts", "")).lstrip("-").isdigit()]
            keys = [time for time, key in packets if key]
            before = [time for time in keys if time <= limit + tolerance]
            if not before and low > 0:
                low = Fraction(0)  # aucune image clé dans la fenêtre précédant l'instant : depuis le début
                count = max(count, covering_count())
                continue
            if not before:
                before = [min(keys)] if keys else [Fraction(0)]
            after = [time for time, _key in packets if time >= limit - tolerance]
            target = max(Fraction(0), min(after)) if after else None
            reach = target if target is not None else limit
            following = [time for time in keys if time > reach + tolerance]
            if following or exhausted:
                return max(Fraction(0), max(before)), target, min(following) if following else None
            count *= 2

    @staticmethod
    def _fraction_or_none(value: object) -> Fraction | None:
        """Valeur FFprobe (« 24000/1001 », « 0.000000 ») en fraction ; None si absente, nulle (« 0/0 ») ou illisible."""
        try:
            fraction = Fraction(str(value))
        except (ValueError, ZeroDivisionError):
            return None
        return fraction or None

    @staticmethod
    def _seek_arg_at_or_after(seconds: Fraction) -> str:
        """``-ss`` au microseconde supérieur (FFmpeg lit ``-ss`` en µs) : jamais avant l'image clé visée, sinon la
        recherche reculerait jusqu'à l'image clé précédente ; jamais plus d'1 µs après."""
        micros = max(0, -((-seconds.numerator * 1_000_000) // seconds.denominator))
        return f"{micros // 1_000_000}.{micros % 1_000_000:06d}"

    def _cut_preview_segment(self, source: Path, output: Path, *, stream_index: int, keyframe_s: Fraction,
                             duration_s: float, signals: TaskSignals,
                             layers: BluRayDolbyVision | None = None) -> float:
        """Segment source copié depuis l'image clé ``keyframe_s`` ; renvoie son instant source (début réel).

        Les images de tête non décodables (RASL d'un GOP ouvert, PTS négatifs après la découpe) sont retirées avec
        leurs RPU / EL ; la première image du segment est vérifiée : l'image clé visée, à l'instant 0.
        ``layers`` : couple Blu-ray Dolby Vision, BL et EL découpées à l'identique puis réunies en P7.
        """
        self._check_cancelled(signals)
        if layers is None:
            self._cut_preview_stream(source, output, stream_index, keyframe_s, duration_s, signals)
        else:
            self._cut_preview_layers(source, output, layers, keyframe_s, duration_s, signals)
        self._check_cancelled(signals)
        payload = json.loads(self._preview_probe(
            [self._ffprobe_path(), "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#1",
             "-show_entries", "packet=pts_time,flags", "-of", "json", *ffprobe_input_args(output)], signals) or "{}")
        first = (payload.get("packets") or [{}])[0]
        try:
            first_time = float(first.get("pts_time"))
        except (TypeError, ValueError):
            first_time = None
        if "K" not in str(first.get("flags") or "") or first_time is None or abs(first_time) > 0.0005:
            raise EncodeError("Aperçu : le segment source ne commence pas par l'image clé attendue "
                              f"({self._seconds_label(float(keyframe_s))}).")
        return float(keyframe_s)

    def _cut_preview_stream(self, source: Path, output: Path, stream_index: int, keyframe_s: Fraction,
                            duration_s: float, signals: TaskSignals, *, label: str = "ffmpeg-preview-source",
                            from_any_picture: bool = False) -> None:
        cmd = self._build_preview_source_segment_cmd(source, output, stream_index=stream_index, start_s=keyframe_s,
                                                     duration_s=max(0.5, duration_s),
                                                     from_any_picture=from_any_picture)
        self._runner._run_cmd(cmd, cwd=output.parent, label=label,
                              progress_cb=lambda line: signals.progress.emit(line),
                              progress_pct_cb=lambda _pct: None, signals=signals)

    def _cut_preview_layers(self, source: Path, output: Path, layers: BluRayDolbyVision, keyframe_s: Fraction,
                            duration_s: float, signals: TaskSignals) -> None:
        """Segment P7 d'une playlist Blu-ray : BL et EL découpées au même instant, réunies (RPU compris)."""
        from core.bluray_dovi import combine_dolby_vision_layers
        from core.matroska.hevc.access_units import HevcStreamCancelled
        from core.matroska.writer import MatroskaWriteCancelled

        work = output.parent / f"{output.stem}.dovi"
        work.mkdir()
        try:
            base, enhancement = work / "base.mkv", work / "enhancement.mkv"
            self._cut_preview_stream(source, base, layers.base_index, keyframe_s, duration_s, signals)
            self._check_cancelled(signals)
            # EL copiée dès l'image clé de la BL : ses images clés peuvent tomber ailleurs (premières images
            # alors reconstruites sans résiduel jusqu'à la sienne).
            self._cut_preview_stream(source, enhancement, layers.enhancement_index, keyframe_s, duration_s, signals,
                                     label="ffmpeg-preview-source-el", from_any_picture=True)
            self._check_cancelled(signals)

            def run(command: list[str], label: str) -> None:
                self._check_cancelled(signals)
                self._runner._run_cmd(command, cwd=work, label=label, signals=signals)

            try:
                combined = combine_dolby_vision_layers(
                    base, enhancement, layers, work, ffmpeg=self._ffmpeg,
                    dovi_tool=self._bins.get("dovi_tool") or "dovi_tool", run=run,
                    cancelled=signals._cancel_event.is_set, name=source.name,
                )
            except (HevcStreamCancelled, MatroskaWriteCancelled) as exc:
                raise TaskCancelledError() from exc
            except (CommandError, OSError, RuntimeError) as exc:
                raise EncodeError(f"Aperçu : couches Dolby Vision Blu-ray non réunies ({exc}).") from exc
            os.replace(combined, output)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _preview_bluray_layers(self, source: Path, stream_index: int, video: VideoEncodeSettings,
                               signals: TaskSignals) -> BluRayDolbyVision | None:
        """Couple Blu-ray à découper en P7 pour l'aperçu : même règle que l'encodage (Copy ou option DV)."""
        from core.bluray import is_bluray_playlist

        if not is_bluray_playlist(source) or not self._needs_bluray_layers(video):
            return None
        pair, _start = self._bluray_dolby_vision_pair(source, signals)
        if pair is None or pair.base_index != stream_index:
            if video.bluray_dolby_vision_pair:
                raise EncodeError("Aperçu : couple Dolby Vision Blu-ray reconnu à l'inspection mais introuvable "
                                  "(dovi_tool indisponible ou en échec ?).")
            return None
        return pair

    @classmethod
    def _with_bluray_el_type(cls, config: EncodeConfig, layers: BluRayDolbyVision | None) -> EncodeConfig:
        """Aperçu d'un couple Blu-ray : type FEL / MEL connu porté par la vidéo, comme à l'encodage."""
        if layers is None or layers.el_type not in {"FEL", "MEL"}:
            return config
        videos = cls._video_tracks(config)
        if not videos:
            return config
        primary = dataclasses.replace(videos[0], bluray_dovi_el_type=layers.el_type)
        if not config.video_tracks:
            return dataclasses.replace(config, video=primary)
        return dataclasses.replace(config, video=primary, video_tracks=[primary, *videos[1:]])

    def _preview_clip_frame_times(self, clip: Path, signals: TaskSignals) -> list[float]:
        """Instants des images décodées du clip (ordre d'affichage), relatifs à sa première image."""
        output = self._preview_probe(
            [self._ffprobe_path(), "-v", "error", "-select_streams", "v:0", "-show_entries",
             "frame=best_effort_timestamp_time", "-of", "csv=p=0", *ffprobe_input_args(clip)], signals, timeout=300.0)
        times = []
        for line in output.splitlines():
            value = line.strip().split(",", 1)[0]
            try:
                times.append(float(value))
            except ValueError:
                continue
        return [time_s - times[0] for time_s in times] if times else []

    def _build_preview_frame_by_rank_cmd(self, clip: Path, output: Path, rank: int, hdr_kind: str) -> list[str]:
        """Extraction de l'image de rang ``rank`` (ordre d'affichage) du clip, tone-mappée pour l'affichage."""
        cmd = [self._ffmpeg, "-hide_banner", "-y"]
        append_ffmpeg_input_args(cmd, clip)
        chain = f"select=eq(n\\,{int(rank)})"
        tonemap = self._preview_image_tonemap_filter(hdr_kind)
        if tonemap:
            chain += "," + tonemap
        cmd.extend(["-map", "0:v:0", "-vf", chain, "-frames:v", "1", "-fps_mode", "passthrough", "-update", "1",
                    "-an", "-sn", "-dn", str(output)])
        return cmd

    @staticmethod
    def _remove_preview_temp(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    @classmethod
    def cleanup_preview_dir(cls, base_dir: Path | str | None) -> int:
        """Supprime tout le contenu de <base_dir>/previews. Renvoie le nombre d'entrées supprimées."""
        if not base_dir:
            return 0
        preview_dir = Path(base_dir) / "previews"
        if not preview_dir.exists():
            return 0
        deleted = 0
        for entry in list(preview_dir.iterdir()):
            try:
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)
                deleted += 1
            except OSError:
                pass
        try:
            preview_dir.rmdir()
        except OSError:
            pass
        return deleted

    def _preview_dynamic_hdr_preferences(
        self,
        source: Path,
        video: VideoEncodeSettings,
    ) -> tuple[bool, bool]:
        has_dv = bool(video.copy_dv)
        has_hdr10plus = bool(video.copy_hdr10plus)
        detected = self._detect_source_dynamic_hdr_presence(source, self._video_stream_from_settings(video))
        if detected is not None:
            detected_dv, detected_hdr10plus = detected
            has_dv = has_dv or detected_dv
            has_hdr10plus = has_hdr10plus or detected_hdr10plus
        return has_dv, has_hdr10plus

    def _preview_output_dir(self, config: EncodeConfig) -> Path:
        from core.bluray import disc_write_conflict
        from core.sidecar_output import encode_input_paths

        base = config.work_dir or config.output.parent or config.source.parent
        folder = Path(base) / "previews"
        if disc_write_conflict(folder / "apercu.mkv", encode_input_paths(config)):
            # Dossier de base dans l'arborescence d'un disque lu (sortie proposée à côté d'une MPLS) : aperçus écrits
            # dans le dossier temporaire du système, jamais sur le disque.
            folder = Path(tempfile.gettempdir()) / "muxiveo-previews"
        return folder

    @staticmethod
    def _preview_token(config: EncodeConfig) -> str:
        raw_stem = (config.output.stem or config.source.stem or "preview").strip()
        safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in raw_stem).strip("._")
        if not safe:
            safe = "preview"
        return f"{safe}_{uuid4().hex[:8]}"

    @staticmethod
    def _seconds_arg(seconds: float) -> str:
        return f"{max(0.0, float(seconds or 0.0)):.3f}"

    @classmethod
    def _seconds_label(cls, seconds: float) -> str:
        seconds = max(0.0, float(seconds or 0.0))
        whole = int(seconds)
        millis = int(round((seconds - whole) * 1000))
        if millis >= 1000:
            whole += 1
            millis -= 1000
        h, rem = divmod(whole, 3600)
        m, s = divmod(rem, 60)
        return f"{h:02d}:{m:02d}:{s:02d}.{millis:03d}"

    def _build_preview_source_segment_cmd(
        self,
        source: Path,
        output: Path,
        *,
        stream_index: int,
        start_s: Fraction | float,
        duration_s: float,
        from_any_picture: bool = False,
    ) -> list[str]:
        """Copie du segment depuis l'image clé ``start_s`` (instant exact) : ``-ss`` au µs supérieur, images de tête
        de PTS négatif (RASL d'un GOP ouvert, non décodables) retirées avec leurs RPU / EL.

        ``from_any_picture`` : copie dès la première image au-delà de ``start_s``, image clé ou non (EL Blu-ray
        découpée à l'image clé de la BL, sans attendre la sienne)."""
        cmd = [
            self._ffmpeg,
            "-hide_banner",
            "-y",
            "-ss", self._seek_arg_at_or_after(Fraction(start_s)),
            "-t", self._seconds_arg(duration_s),
        ]
        append_ffmpeg_input_args(cmd, source)
        cmd.extend([
            "-map", f"0:{int(stream_index)}",
            "-c:v", "copy",
            "-bsf:v", "noise=drop=lt(pts\\,0)",
            "-an",
            "-sn",
            "-dn",
            "-map_metadata", "-1",
            *(["-copyinkf"] if from_any_picture else []),
            *matroska_output_args(self._ffmpeg, output),
            str(output),
        ])
        return cmd

    def _build_preview_image_extract_cmd(self, source: Path, output: Path) -> list[str]:
        cmd = [
            self._ffmpeg,
            "-hide_banner",
            "-y",
        ]
        append_ffmpeg_input_args(cmd, source)
        cmd.extend([
            "-frames:v", "1",
            "-update", "1",
            str(output),
        ])
        return cmd

    @staticmethod
    def _preview_image_zscale_tonemap_filter(hdr_kind: str) -> str:
        """Repli HDR → SDR via zscale + tonemap (CPU) : :func:`core.workflows.hdr_preview.zscale_tonemap_filter`."""
        from core.workflows.hdr_preview import zscale_tonemap_filter

        return zscale_tonemap_filter(hdr_kind)

    @staticmethod
    def _preview_image_libplacebo_filter(hdr_kind: str) -> str:
        """Filtre HDR → SDR via libplacebo : :func:`core.workflows.hdr_preview.libplacebo_tonemap_filter`."""
        from core.workflows.hdr_preview import libplacebo_tonemap_filter

        return libplacebo_tonemap_filter(hdr_kind)

    def _has_libplacebo(self) -> bool:
        cached = getattr(self, "_libplacebo_available", None)
        if cached is not None:
            return bool(cached)
        from core.workflows.hdr_preview import has_libplacebo

        self._libplacebo_available = has_libplacebo(self._ffmpeg)
        return self._libplacebo_available

    def _preview_image_tonemap_filter(self, hdr_kind: str) -> str:
        if not hdr_kind:
            return ""
        if self._has_libplacebo():
            return self._preview_image_libplacebo_filter(hdr_kind)
        return self._preview_image_zscale_tonemap_filter(hdr_kind)

    def _build_preview_image_extract_from_source_cmd(
        self,
        source: Path,
        output: Path,
        *,
        scene_time_s: float,
        stream_index: int,
        hdr_kind: str = "",
    ) -> list[str]:
        cmd = [
            self._ffmpeg,
            "-hide_banner",
            "-y",
            "-ss", self._seconds_arg(scene_time_s),
        ]
        append_ffmpeg_input_args(cmd, source)
        cmd.extend([
            "-map", f"0:{int(stream_index)}",
            "-frames:v", "1",
            "-update", "1",
            "-an", "-sn", "-dn",
        ])
        tonemap = self._preview_image_tonemap_filter(hdr_kind)
        if tonemap:
            cmd += ["-vf", tonemap]
        cmd.append(str(output))
        return cmd

    def _preview_encode_config(
        self,
        config: EncodeConfig,
        *,
        source_segment: Path,
        output: Path,
        clip_duration_s: float,
    ) -> EncodeConfig:
        original_video = self._primary_video_settings(config)
        if original_video.restores() and original_video.restoration.animation == "auto":
            # Genre lu sur la configuration d'origine (balise de sortie, sinon source) : le segment n'en porte plus.
            animated = self._is_animation(config, original_video)
            original_video = replace(original_video, restoration=replace(original_video.restoration,
                                                                         animation="on" if animated else "off"))
        video = replace(
            original_video,
            source_path=source_segment,
            stream_index=0,
            # HDR10+ généré : préparé sur le segment lui-même (mesure jamais gardée dans le cache du HDR Studio).
            generated_hdr10plus_json=None,
            hdr10plus_generation_method="",
            hdr10plus_generation_cache_write=False,
        )
        if video.codec != "copy" and video.quality_mode == QualityMode.SIZE:
            video = replace(
                video,
                quality_mode=QualityMode.BITRATE,
                bitrate_kbps=self._size_to_bitrate_kbps(config),
            )
        return EncodeConfig(
            source=source_segment,
            output=output,
            video=video,
            video_tracks=[video],
            audio_tracks=[],
            copy_subtitles=False,
            subtitle_tracks=[],
            keep_chapters=False,
            chapter_overrides=[],
            attachment_streams=[],
            extra_attachments=[],
            tag_sources=[],
            tag_overrides={},
            track_meta_edits=[],
            track_time_offsets=[],
            file_title="",
            duration_s=clip_duration_s,
            copy_dv=video.copy_dv,
            copy_hdr10plus=video.copy_hdr10plus,
            dovi_profile=video.dovi_profile,
            work_dir=output.parent,
            tmdb_cover=None,
            write_nfo=False,
            allow_validation_override=False,
        )

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    def validate(self, config: EncodeConfig) -> list[str]:
        config = self.resolve_dovi_sources(config)
        config = self.resolve_source_color_transfer(config)
        plan = _build_encode_plan_data(
            config,
            resolve_subtitle_tracks=lambda _config, _all_sources: ([], False),
            resolve_global_tags=self._resolve_global_tags,
            video_tracks=self._video_tracks,
            video_source_from_settings=self._video_source_from_settings,
            video_source_path=self._video_source_path,
            video_stream_index=self._video_stream_index,
            video_map_key=self._video_map_key,
        )
        errors = _validate_encode_config_plan(
            config,
            planned_video_tracks=plan.video_tracks,
            dir_writable=_is_dir_writable_plan,
        )
        errors.extend(_video_settings_errors_plan(self._video_tracks(config)))
        errors.extend(self._sync_rewrite_errors(config))
        # Chaque backend présent valide la configuration : une piste NVEncC
        # secondaire ne doit pas échapper à ses contrôles.
        for backend in self._backends_for_config(config):
            for error in backend.validate(config, plan=plan, ctx=self._backend_context(plan=plan)):
                if error not in errors:
                    errors.append(error)
        errors.extend(self._dovi_multi_track_errors(config))
        errors.extend(error for error in self._dovi_policy_errors(config) if error not in errors)
        errors.extend(error for error in self._hdr10plus_generation_errors(config) if error not in errors)
        errors.extend(self._raw_copy_errors(config))
        errors.extend(self.size_target_errors(config))
        errors.extend(self._interpolation_validation_errors(config))
        errors.extend(self._restoration_validation_errors(config))
        errors.extend(self._nlmeans_depth_errors(config))
        # Backend natif strict : toute incompatibilité est signalée avant
        # l'encodage lourd, aucun repli FFmpeg n'est autorisé.
        mux_decision = self.select_mux_backend(config)
        if mux_decision.requested == "native" and mux_decision.diagnostics:
            errors.extend(
                f"Backend natif indisponible : {reason}."
                for reason in mux_decision.diagnostics
            )
        errors.extend(self._planned_p7_errors(config))
        return errors

    def _planned_p7_errors(self, config: EncodeConfig) -> list[str]:
        """Refus de la substitution prévue (vidéo supplémentaire du titre, EL physique…), dès la validation."""
        from core.workflows.encode.bluray_p7 import planned_substitution

        chosen = [video for video in self._video_tracks(config)
                  if video.bluray_dolby_vision_pair and self._requests_bluray_layers(config, video)]
        if not chosen:
            return []
        try:
            planned_substitution(config, chosen)
        except ValueError as exc:
            return [str(exc)]
        return []

    @staticmethod
    def _check_inspected_streams(config: EncodeConfig, plan, inventory: dict) -> None:
        """Flux retenus face à l'inventaire du lancement : PID et codec relevés à la sélection (une playlist modifiée
        depuis désignerait d'autres flux sous les mêmes index). Sans relevé (job écrit à la main) : rien à confronter."""
        from core.i18n import translate_text
        from core.workflows.remux_bluray_dovi import playlist_key

        key = playlist_key(plan.source)
        changed = "Playlist Blu-ray modifiée depuis son inspection ; rechargez-la"
        for text, (pid, codec) in config.inspected_streams.items():
            path, _sep, index = text.rpartition("|")
            if playlist_key(path) != key or not index.isdigit() or (
                    int(index) not in plan.retained and int(index) not in (plan.pair.base_index,
                                                                            plan.pair.enhancement_index)):
                continue
            entry = inventory.get(int(index))
            found = tuple(entry.signature) if entry is not None else ()
            if len(found) < 3:
                raise EncodeError(translate_text(changed + " (flux {index} absent).", index=index))
            if pid is not None and found[0] != pid:
                raise EncodeError(translate_text(changed + " (flux {index} : PID {pid} inspecté).", index=index,
                                                 pid=f"{pid:#x}"))
            if codec and str(found[2] or "").upper() != codec.upper():
                raise EncodeError(translate_text(changed + " (flux {index} : {codec} inspecté).", index=index,
                                                 codec=codec))

    @staticmethod
    def _depends_on_playlist_timeline(config: EncodeConfig, playlist: Path) -> bool:
        """Le job place autre chose que la playlist sur sa chronologie : piste d'un autre fichier, calibration."""
        from core.workflows.remux_bluray_dovi import playlist_key

        key = playlist_key(playlist)
        paths = [config.source, *(video.source_path or config.source for video in (
            list(config.video_tracks) or ([config.video] if config.video is not None else []))),
                 *(audio.source_path or config.source for audio in config.audio_tracks),
                 *(path for path, _index in config.subtitle_tracks)]
        lines = {(Path(path), int(index)) for path, index in config.subtitle_tracks}
        lines |= {(Path(audio.source_path or config.source), int(audio.stream_index)) for audio in config.audio_tracks}
        lines |= {(Path(video.source_path or config.source), int(video.stream_index or 0)) for video in (
            list(config.video_tracks) or ([config.video] if config.video is not None else []))}
        return (any(playlist_key(path) != key for path in paths)
                or any((offset.calibration or offset.measured)
                       and (Path(offset.source_path), int(offset.stream_index)) in lines  # mesure d'une ligne retenue
                       for offset in config.track_time_offsets))

    def _require_video_first(self, artifact: Path, source: Path, signals: TaskSignals | None) -> None:
        """L'encodage exige la vidéo P7 en tête de l'artefact (décision de l'utilisateur, 2026-12-07) : une piste qui
        la précède ferait recaler la sortie par FFmpeg et les étapes vidéo seules sur un autre départ. Le remux, lui,
        garde chaque piste à sa place : refus explicite qui l'indique."""
        from core.i18n import translate_text
        from core.subprocess_utils import ProbeCancelledError

        try:
            payload = self._hdr_metadata_service.ffprobe_streams_payload(
                artifact, cancel_event=signals._cancel_event if signals is not None else None) or {}
        except ProbeCancelledError as exc:
            raise TaskCancelledError() from exc
        video = next((stream for stream in self._ffprobe_stream_dicts(payload) if stream.get("index") == 0), {})
        try:
            late_s = float(video.get("start_time"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            late_s = math.nan
        if video.get("codec_type") != "video" or not math.isfinite(late_s):
            raise EncodeError(translate_text("Départ de la vidéo Dolby Vision illisible dans {name}.", name=artifact.name))
        late_ms = max(1, round(late_s * 1000))
        if late_s > 0.0005:  # premier tick (1 ms) exigé
            raise EncodeError(translate_text(
                "{name} : une piste de la playlist démarre {ms} ms avant la vidéo Dolby Vision ; encodage non pris en "
                "charge. Remuxez d'abord la playlist (chaque piste y garde sa place), puis encodez le remux.",
                name=source.name, ms=late_ms))

    def _p7_subtitle_shift_errors(self, config: EncodeConfig, artifacts: list[Path], selected_backend: str,
                                  signals: TaskSignals | None = None) -> list[str]:
        """D2 : sous-titre PGS d'un artefact P7 avancé avant zéro, en muxage FFmpeg (qui écarte les jeux passés sous
        zéro ; l'assemblage natif reprend l'état à zéro). Chronologie décodée attendue (tous les jeux, décalés)
        comparée à celle des seuls jeux conservés, jusqu'au premier début d'époque après zéro (au-delà, les deux
        décodeurs repartent du même état) : différence ou jeu indécodable → refus."""
        if selected_backend == "native" or not artifacts:
            return []
        from core.bluray_p7.pgs import Chronology, PgsDecodeError, normalized, split_segments
        from core.i18n import translate_text
        from core.matroska.reader import MatroskaReader

        retained = {(Path(path), int(index)) for path, index in config.subtitle_tracks}
        errors = []
        for offset in config.track_time_offsets:
            key = (Path(offset.source_path), int(offset.stream_index))
            if offset.track_type.strip().lower() != "subtitle" or key[0] not in artifacts or key not in retained:
                continue
            shift: float = offset.offset_ms
            if offset.calibration:
                segments = offset.calibration.get("segments") or [{}]
                shift = float(segments[0].get("shift_ms", 0) or 0)
            if shift >= 0:
                continue
            self._check_cancelled(signals)
            reader = MatroskaReader(key[0])
            number = reader.tracks()[key[1]].number
            expected, kept = Chronology(), Chronology()
            lost = True  # jeu conservé indécodable sans les jeux coupés : perte
            try:
                horizon = None
                for block in reader.blocks(track_numbers={number}):
                    time_ms = round(block.timestamp_ms + shift)
                    segments = split_segments(block.payload)
                    if time_ms > 0 and horizon is None and segments and len(segments[0]) > 10 \
                            and segments[0][0] == 0x16 and segments[0][10] == 0x80:
                        horizon = time_ms
                        break
                    try:
                        expected.add(time_ms, segments, block.duration_ms)
                    except PgsDecodeError:
                        lost = False  # source déjà indécodable : copiée telle quelle (r54), rien à comparer
                        break
                    if time_ms >= 0:
                        kept.add(time_ms, segments, block.duration_ms)
                if not lost:
                    continue

                def shown(built: Chronology) -> list:
                    changes = [change for change in built.finish() if horizon is None or change.time < horizon]
                    before = [change for change in changes if change.time <= 0]
                    head = [replace_change(before[-1], 0)] if before and not before[-1].empty else []
                    return normalized([*head, *(change for change in changes if change.time > 0)])

                def replace_change(change, time):
                    return dataclasses.replace(change, time=time)

                lost = [(c.time, c.image, c.forced) for c in shown(expected)] != \
                    [(c.time, c.image, c.forced) for c in shown(kept)]
            except (PgsDecodeError, ValueError, IndexError):
                pass
            if lost:
                errors.append(translate_text(
                    "Sous-titre PGS #{index} de la playlist avancé de {ms} ms : muxage natif requis (le muxage FFmpeg "
                    "perdrait l'image qui chevauche le début).", index=key[1], ms=round(-shift)))
        return errors
    def _backends_for_config(self, config: EncodeConfig) -> list[Any]:
        """Backends distincts des pistes vidéo (backend de la piste principale en tête)."""
        backends = [self._backend_for_config(config)]
        for video in self._video_tracks(config):
            backend = self._backend_for_codec(video.codec)
            if all(getattr(known, "backend_id", None) != backend.backend_id for known in backends):
                backends.append(backend)
        return backends

    # ------------------------------------------------------------------
    # Dolby Vision : décision par piste (matrice V30, dovi_policy)
    # ------------------------------------------------------------------

    def _dovi_sub_profile(
        self, source: Path, stream_index: int, *, allow_tool_fallback: bool = False,
        cancel_event: threading.Event | None = None,
    ) -> _DoviSubProfile:
        """Sous-profil DV d'un flux : mediainfo par flux (mis en cache), repli dovi_tool borné sur demande.

        ``cancel_event`` : jeton du job (défaut : celui des sondes internes) ; :class:`ProbeCancelledError`."""
        # Flux brut, TS sans descripteur : seuls les RPU signalent le Dolby Vision.
        silent = Path(source).suffix.lower() in RAW_HEVC_SUFFIXES
        transfer = ""
        if silent or Path(source).suffix.lower() in MPEGTS_SUFFIXES:
            stream = self._stream_info(Path(source), int(stream_index))
            transfer = str(stream.get("color_transfer") or "")
            silent = silent or (stream.get("codec_name") == "hevc" and transfer not in SDR_TRANSFERS)
        allow_tool_fallback = allow_tool_fallback or silent
        cache: dict[tuple, _DoviSubProfile] = self.__dict__.setdefault("_dovi_sub_profile_cache", {})
        try:
            stat = Path(source).stat()
            key: tuple = (str(Path(source).resolve()), int(stream_index), stat.st_size, stat.st_mtime_ns)
        except OSError:
            key = (str(source), int(stream_index), -1, -1)
        tried: set[tuple] = self.__dict__.setdefault("_dovi_tool_fallback_done", set())
        cached = cache.get(key)
        if cached is not None and (cached is not _DoviSubProfile.UNKNOWN or not allow_tool_fallback or key in tried):
            return cached
        detector = _DoviProfileDetector(
            dovi_tool_bin=self._bins.get("dovi_tool") or "dovi_tool",
            ffmpeg_bin=self._ffmpeg,
            ffprobe_bin=self._ffprobe_path(),
        )
        sub_profile: _DoviSubProfile | None = cached
        if sub_profile is None:
            sub_profile = detector.detect_from_mediainfo(
                self._load_mediainfo_video_track(Path(source), int(stream_index))
            ).sub_profile
        if sub_profile is _DoviSubProfile.UNKNOWN:
            # Record DOVI ffprobe du flux (payload en cache) : sans mediainfo, piste secondaire.
            sub_profile = detector.detect_from_ffprobe_stream(
                self._stream_info(Path(source), int(stream_index))
            ).sub_profile
        if sub_profile is _DoviSubProfile.UNKNOWN and allow_tool_fallback and key not in tried:
            presence = None if silent else self._detect_source_dynamic_hdr_presence(Path(source), int(stream_index))
            if presence is None or presence[0]:
                # Extraction ciblée du flux choisi (première piste lue directement).
                first = int(stream_index) == self._first_video_stream_index(Path(source))
                found = detector.detect_from_dovi_tool(
                    Path(source), stream_index=None if first else int(stream_index),
                    cancel_event=cancel_event or self._probe_cancel_event,
                )
                if silent or transfer:  # TS en base SDR compris (P8.2)
                    found = detector.with_base_transfer(found, transfer)
                sub_profile = found.sub_profile
            tried.add(key)  # sonde menée à son terme : une annulation ne fige rien
        cache[key] = sub_profile
        return sub_profile

    def _first_video_stream_index(self, source: Path) -> int:
        payload = self._ffprobe_streams_payload(Path(source)) or {}
        for stream in self._ffprobe_stream_dicts(payload):
            if stream.get("codec_type") == "video" and isinstance(index := stream.get("index"), int):
                return index
        return 0

    def resolve_dovi_sources(
        self, config: EncodeConfig, *, allow_tool_fallback: bool = False, signals: TaskSignals | None = None,
    ) -> EncodeConfig:
        """Sous-profil DV et conversion P5 des pistes vidéo (avant validation, aperçu et exécution).

        Une piste en Copy sans « Normaliser » n'est ni analysée ni transformée. ``signals`` : job en préparation,
        dont l'annulation arrête la sonde en cours.
        """
        from core.subprocess_utils import ProbeCancelledError

        try:
            return self._resolved_dovi_sources(
                config, allow_tool_fallback=allow_tool_fallback,
                cancel_event=signals._cancel_event if signals is not None else None)
        except ProbeCancelledError:
            if signals is not None and signals._cancel_event.is_set():
                raise TaskCancelledError() from None
            raise

    def _resolved_dovi_sources(
        self, config: EncodeConfig, *, allow_tool_fallback: bool, cancel_event: threading.Event | None,
    ) -> EncodeConfig:
        tracks = self._video_tracks(config)
        resolved: list[VideoEncodeSettings] = []
        changed = False
        for video in tracks:
            normalize = video.copy_dv and str(video.dovi_profile or "0").strip() == _NORMALIZE_P81
            if video.codec == "copy" and video.copy_dv and not normalize:
                signalled = self._with_missing_dovi_record(
                    config, video, allow_tool_fallback=allow_tool_fallback, cancel_event=cancel_event)
                changed = changed or signalled != video
                video = signalled
            # Copy + HDR10+ généré : sous-profil seul (refus P5 / image de base non PQ), flux jamais transformé.
            if video.bluray_base_only or (video.codec == "copy" and not normalize and not _generates_hdr10plus(video)):
                resolved.append(video)
                continue
            if video.bluray_dovi_el_type in {"FEL", "MEL"}:
                sub_profile = _sub_profile_from_value(f"p7_{video.bluray_dovi_el_type.lower()}")
            else:
                sub_profile = self._dovi_sub_profile(
                    self._video_source_from_settings(config, video),
                    self._video_stream_from_settings(video),
                    allow_tool_fallback=allow_tool_fallback, cancel_event=cancel_event,
                )
            value = sub_profile.value if sub_profile is not _DoviSubProfile.UNKNOWN else video.dovi_source_profile
            p5 = video.codec != "copy" and (
                video.p5_to_hdr10 or _sub_profile_from_value(value) is _DoviSubProfile.P5
            )
            if value != video.dovi_source_profile or p5 != video.p5_to_hdr10:
                video = dataclasses.replace(video, dovi_source_profile=value, p5_to_hdr10=p5)
                changed = True
            geometry = self._resolve_ffmpeg_dovi_geometry(config, video)
            changed = changed or geometry != video
            resolved.append(geometry)
        if not changed:
            return config
        return dataclasses.replace(config, video=resolved[0], video_tracks=resolved)

    def _with_missing_dovi_record(
        self, config: EncodeConfig, video: VideoEncodeSettings, *, allow_tool_fallback: bool,
        cancel_event: threading.Event | None = None,
    ) -> VideoEncodeSettings:
        """Vidéo copiée que sa source ne signale pas (HEVC brut, TS sans descripteur) : record à écrire en sortie."""
        source, index = self._video_source_from_settings(config, video), self._video_stream_from_settings(video)
        stream = self._stream_info(source, index)
        side_data = stream.get("side_data_list")
        declared = any(isinstance(side, dict) and "dv_profile" in side
                       for side in (side_data if isinstance(side_data, list) else ()))
        if video.bluray_base_only or not stream or declared:
            return dataclasses.replace(video, copied_dovi_record=None, copied_dovi_unsignalled=False)
        # Sous-profil inconnu (base d'un P8 au transfert non déclaré) : aucune compatibilité supposée.
        profile, compat_id = {
            _DoviSubProfile.P5: (5, 0), _DoviSubProfile.P7_FEL: (7, 6), _DoviSubProfile.P7_MEL: (7, 6),
            _DoviSubProfile.P8_0: (8, 0), _DoviSubProfile.P8_1: (8, 1), _DoviSubProfile.P8_2: (8, 2),
            _DoviSubProfile.P8_4: (8, 4),
        }.get(self._dovi_sub_profile(source, index, allow_tool_fallback=allow_tool_fallback,
                                     cancel_event=cancel_event), (0, 0))
        record = DolbyVisionConfigRecord(
            profile=profile, rpu_present=True, el_present=profile == 7, bl_present=True, bl_signal_compat_id=compat_id,
            level=sanitize_dovi_level(minimum_dovi_level(
                int(str(stream.get("width") or 0)), int(str(stream.get("height") or 0)), fps := _stream_fps(stream) or 0.0),
                fps=fps),
        ) if profile else None
        return dataclasses.replace(video, copied_dovi_record=record, copied_dovi_unsignalled=record is None)

    def _resolve_ffmpeg_dovi_geometry(self, config: EncodeConfig, video: VideoEncodeSettings) -> VideoEncodeSettings:
        """Recadrage Dolby Vision d'un réencodage FFmpeg et recadrage que le RPU doit suivre.

        NVEncC applique la même règle NVENC dans son routage (RPU passé à l'encodeur).
        """
        if not video.copy_dv or video.codec == "copy" or _is_nvencc_codec_runtime(video.codec):
            return video
        from core.workflows.encode.runtime.dovi_geometry import (
            nvencc_dovi_resize_changes_scale, resolve_ffmpeg_dovi_geometry,
        )

        source = self._video_source_from_settings(config, video)
        stream_index = self._video_stream_from_settings(video)
        try:
            dimensions = self._source_video_dimensions(source, stream_index=stream_index)
        except Exception:
            return video
        l5_offsets = None
        if _is_nvenc_hevc(video.codec) and not nvencc_dovi_resize_changes_scale(video, dimensions):
            l5_offsets = self._probe_dovi_l5_offsets(source, stream_index=stream_index)
        return resolve_ffmpeg_dovi_geometry(video, dimensions, l5_offsets=l5_offsets)

    @staticmethod
    def _dovi_plan(video: VideoEncodeSettings) -> _DoviPlan:
        return _resolve_dovi_plan(
            codec=video.codec,
            copy_dv=video.copy_dv,
            dovi_profile=video.dovi_profile,
            sub_profile=_sub_profile_from_value(video.dovi_source_profile),
            bake_dovi_fel=video.bake_dovi_fel,
        )

    def _dovi_policy_errors(self, config: EncodeConfig) -> list[str]:
        """Matrice V30 (combinaisons impossibles), cohérence profil / transfert, conversion P5 possible."""
        errors: list[str] = []
        for index, video in enumerate(self._video_tracks(config), start=1):
            plan = self._dovi_plan(video)
            if plan.passthrough:
                continue
            if plan.error:
                errors.append(f"Piste vidéo #{index} — {plan.error}")
            if video.copy_dv and video.codec != "copy" and plan.output_profile:
                transfer_error = _dovi_transfer_error(plan.output_profile, _output_hdr_transfer(video))
                if transfer_error:
                    errors.append(f"Piste vidéo #{index} — {transfer_error}")
            if video.p5_to_hdr10 and not self._p5_conversion_available(config, video):
                errors.append(
                    f"Piste vidéo #{index} — source Dolby Vision P5 : conversion des couleurs impossible, "
                    "FFmpeg sans libplacebo/Vulkan fonctionnel"
                    + (
                        " (conversion native NVEncC non applicable : tone-mapping, interpolation, "
                        "préfiltres, entrée HEVC brute ou NVEncC sans libdovi/libplacebo)."
                        if _is_nvencc_codec_runtime(video.codec)
                        else "."
                    )
                )
        return errors

    def _hdr10plus_generation_errors(self, config: EncodeConfig) -> list[str]:
        """HDR10+ généré : image de base PQ requise (P8.2 SDR, P8.4 HLG refusés), jamais Copy d'une P5 (IPT)."""
        errors: list[str] = []
        for index, video in enumerate(self._video_tracks(config), start=1):
            if not _generates_hdr10plus(video):
                continue
            sub_profile = _sub_profile_from_value(video.dovi_source_profile)
            if sub_profile in {_DoviSubProfile.P8_2, _DoviSubProfile.P8_4}:
                errors.append(f"Piste vidéo #{index} — HDR10+ généré : image de base {sub_profile.label} non PQ "
                              "(SDR ou HLG), aucun HDR10+ possible.")
            elif sub_profile is _DoviSubProfile.P5 and video.codec == "copy":
                errors.append(f"Piste vidéo #{index} — HDR10+ généré : en copie, l'image de base d'une source "
                              "Dolby Vision P5 (IPT) ne peut pas porter de HDR10+ ; réencoder la piste.")
        return errors

    def _raw_copy_errors(self, config: EncodeConfig) -> list[str]:
        """Copie d'un flux H.264 brut à images B : sans horodatage, FFmpeg ne peut pas l'écrire en Matroska (HEVC :
        MKV daté préparé au lancement)."""
        errors: list[str] = []
        for index, video in enumerate(self._video_tracks(config), start=1):
            source = self._video_source_from_settings(config, video)
            if video.codec != "copy" or source.suffix.lower() not in RAW_ANNEXB_SUFFIXES - RAW_HEVC_SUFFIXES:
                continue
            if self._stream_info(source, self._video_stream_from_settings(video)).get("has_b_frames"):
                errors.append(f"Piste vidéo #{index} — copie impossible : {source.name} est un flux brut sans "
                              "horodatage et ses images B sont réordonnées ; choisissez un encodeur.")
        return errors

    def _raw_copies(self, config: EncodeConfig) -> list[Path]:
        """Flux HEVC bruts copiés à écrire d'abord en MKV daté."""
        from core.workflows.encode.raw_copy import raw_copies

        return raw_copies(config, lambda source: bool(self._stream_info(source, 0).get("has_b_frames")))

    def _with_planned_raw_copies(self, config: EncodeConfig) -> EncodeConfig:
        """Configuration prévue (aperçu, choix du muxage) : flux bruts lus dans leur futur MKV, rien n'est écrit."""
        from core.workflows.encode.raw_copy import prepared_path, substitute
        from core.workflows.remux_raw_video import PLANNED_WORK_DIR

        return substitute(config, {source: prepared_path(source, rank, PLANNED_WORK_DIR)
                                   for rank, source in enumerate(self._raw_copies(config))})

    def _prepare_raw_copies(self, config: EncodeConfig, work_dir: Path, signals: TaskSignals | None) -> EncodeConfig:
        """Flux HEVC bruts copiés écrits en MKV daté (ordre d'affichage et cadence du flux), configuration substituée."""
        from core.i18n import translate_text
        from core.matroska.hevc.access_units import HevcStreamCancelled
        from core.matroska.writer import MatroskaWriteCancelled
        from core.subprocess_utils import ProbeCancelledError
        from core.workflows.encode.raw_copy import prepared_path, substitute
        from core.workflows.remux_raw_video import write_dated_mkv

        prepared: dict[Path, Path] = {}
        cancel = signals._cancel_event if signals is not None else threading.Event()
        space = WriteSpace(cancelled=cancel.is_set, warn=lambda message: self.log_message.emit("WARN", message))
        for rank, source in enumerate(self._raw_copies(config)):
            target = prepared_path(source, rank, work_dir)

            def progress(percent: int, name: str = source.name) -> None:
                if signals is not None:
                    signals.progress.emit(translate_text("Préparation de {name} : {percent} %", name=name, percent=percent))

            def run(command: list[str], _label: str) -> object:
                return self._runner._run_cmd(command, cwd=work_dir, label="raw-header", signals=signals)

            try:
                with space.writing(target, source.stat().st_size):
                    write_dated_mkv(
                        source, target, ffmpeg=self._ffmpeg, ffprobe=self._ffprobe_path(),
                        dovi_tool=self._bins.get("dovi_tool") or "dovi_tool", run=run, cancel=cancel,
                        log=self.log_message.emit, progress=progress)
            except (HevcStreamCancelled, MatroskaWriteCancelled, ProbeCancelledError) as exc:
                raise TaskCancelledError() from exc
            except (TaskCancelledError, EncodeError):
                raise
            except (RuntimeError, OSError, ValueError) as exc:  # RemuxError, CommandError compris
                self._check_cancelled(signals)
                raise EncodeError(str(exc)) from exc
            prepared[source] = target
        return substitute(config, prepared)

    def _p5_conversion_available(self, config: EncodeConfig, video: VideoEncodeSettings) -> bool:
        """Capacité du parcours réellement retenu : NVEncC natif (routage) ou FFmpeg libplacebo."""
        if _is_nvencc_codec_runtime(video.codec):
            try:
                if self._resolve_nvencc_input_routing(config).p5_native:
                    return True
            except EncodeError:
                pass
        return self._ffmpeg_libplacebo_ready()

    def _ffmpeg_libplacebo_ready(self) -> bool:
        """Filtre libplacebo présent et fonctionnel : :func:`core.workflows.hdr_preview.libplacebo_ready`."""
        from core.workflows.hdr_preview import libplacebo_ready

        return libplacebo_ready(self._ffmpeg)

    def _nvencc_p5_features_ok(self) -> bool:
        signature = _binary_signature(self._nvencc_bin)
        if signature is None:
            return False
        cache: dict[tuple, bool] = self.__dict__.setdefault("_nvencc_p5_feature_cache", {})
        if signature not in cache:
            cache[signature] = _nvencc_p5_features(signature[0])
        return cache[signature]

    def _nvencc_libplacebo_ready(self) -> bool:
        """libplacebo compilé dans NVEncC : tone-mapping natif (sinon pipe FFmpeg)."""
        signature = _binary_signature(self._nvencc_bin)
        if signature is None:
            return False
        cache: dict[tuple, bool] = self.__dict__.setdefault("_nvencc_libplacebo_cache", {})
        if signature not in cache:
            cache[signature] = bool(_nvencc_features(signature[0]).get("libplacebo"))
        return cache[signature]

    def _nvencc_p5_native_ready(self) -> bool:
        """Conversion P5 native : prérequis compilés et sonde réussie (ou pas encore exécutée)."""
        if not self._nvencc_p5_features_ok():
            return False
        signature = _binary_signature(self._nvencc_bin)
        probes: dict[tuple, bool] = self.__dict__.setdefault("_nvencc_p5_probe_cache", {})
        return probes.get(signature, True) if signature is not None else False

    def _ensure_nvencc_p5_probe(self, work_dir: Path) -> None:
        """Sonde réelle de la conversion P5 native (une fois par binaire NVEncC)."""
        signature = _binary_signature(self._nvencc_bin)
        if signature is None or not self._nvencc_p5_features_ok():
            return
        probes: dict[tuple, bool] = self.__dict__.setdefault("_nvencc_p5_probe_cache", {})
        if signature in probes:
            return
        self.log_message.emit("INFO", "Vérification de la conversion Dolby Vision P5 par NVEncC…")
        result = _run_nvencc_p5_probe(
            nvencc_bin=signature[0],
            ffmpeg_bin=self._ffmpeg,
            dovi_tool_bin=self._bins.get("dovi_tool") or "dovi_tool",
            work_dir=work_dir,
            build_command=lambda nvencc, video, output, source: _build_nvencc_command_runtime(
                nvencc, video, output, input_path=source, input_reader="avhw",
            ),
            has_ffmpeg_libplacebo=self._ffmpeg_libplacebo_ready(),
        )
        probes[signature] = result.ok
        if result.ok:
            self.log_message.emit("INFO", "Conversion P5 native NVEncC validée.")
        else:
            self.log_message.emit(
                "WARN",
                f"Conversion P5 native NVEncC écartée ({result.reason}) : conversion par FFmpeg (libplacebo).",
            )

    @staticmethod
    def _needs_bluray_layers(video: VideoEncodeSettings) -> bool:
        """Vidéo à lire en P7 complète (BL + EL) : Copy ou option Dolby Vision, hors base seule."""
        if video.bluray_base_only:
            return False
        return bool(video.codec == "copy" or video.copy_dv or video.bake_dovi_fel or _generates_hdr10plus(video))

    def _bluray_dolby_vision_pair(
        self, source: Path, signals: TaskSignals | None,
    ) -> tuple[BluRayDolbyVision | None, float]:
        """Couple BL / EL d'une playlist et départ de la BL sur la playlist entière (s)."""
        from core.bluray_dovi import detect_bluray_dolby_vision
        from core.subprocess_utils import ProbeCancelledError

        cancel_event = signals._cancel_event if signals is not None else None
        detector = _DoviProfileDetector(ffmpeg_bin=self._ffmpeg, dovi_tool_bin=self._bins.get("dovi_tool") or "dovi_tool")
        try:
            payload = self._hdr_metadata_service.ffprobe_streams_payload(source, cancel_event=cancel_event) or {}
            streams = self._ffprobe_stream_dicts(payload)
            pair = detect_bluray_dolby_vision(
                source, streams, detector, ffprobe=self._ffprobe_path(), cancel_event=cancel_event,
                rejected=lambda reason: self.log_message.emit("WARN", reason),
            )
        except ProbeCancelledError as exc:
            raise TaskCancelledError() from exc
        self._check_cancelled(signals)
        start_offset_s = 0.0
        if pair is not None:
            base = next((stream for stream in streams if stream.get("index") == pair.base_index), {})
            if base.get("start_time") not in (None, "N/A"):
                container = payload.get("format")
                origin = timestamp_seconds(container.get("start_time") if isinstance(container, dict) else None)
                start_offset_s = max(0.0, timestamp_seconds(base["start_time"]) - origin)
        return pair, start_offset_s

    def _prepared_p7_el_type(self, artifact: Path, pair: BluRayDolbyVision, signals: TaskSignals | None) -> str:
        """Type FEL / MEL du couple, relu sur la vidéo P7 reconstituée s'il n'a pas été identifié à l'inspection."""
        if pair.el_type in {"FEL", "MEL"}:
            return pair.el_type
        from core.subprocess_utils import ProbeCancelledError

        detector = _DoviProfileDetector(ffmpeg_bin=self._ffmpeg, dovi_tool_bin=self._bins.get("dovi_tool") or "dovi_tool")
        try:
            found = detector.detect_from_dovi_tool(
                artifact, cancel_event=signals._cancel_event if signals is not None else None,
            )
        except ProbeCancelledError as exc:
            raise TaskCancelledError() from exc
        self._check_cancelled(signals)
        if found.profile == 7 and found.el_type in {"FEL", "MEL"}:
            return found.el_type
        from core.i18n import translate_text

        raise EncodeError(translate_text(
            "Dolby Vision P7 Blu-ray : type FEL/MEL illisible sur la vidéo reconstituée ({name}).", name=artifact.name))

    def _with_planned_p7(self, config: EncodeConfig, converted: Callable[[VideoEncodeSettings], bool]) -> EncodeConfig:
        """Configuration prévue : playlists des vidéos ``converted`` lues dans leur artefact (vidéo, BL brute, audio,
        sous-titres explicites ; rien n'est lu) — même substitution qu'à l'exécution."""
        from core.workflows.encode.bluray_p7 import planned_substitution

        chosen = [video for video in self._video_tracks(config) if converted(video)]
        if not chosen:
            return config
        if config.copy_subtitles and not config.subtitle_tracks:
            # Copie générique résolue comme au lancement (liste explicite, même ordre) : même plan, même muxage.
            subtitles, complete = self._resolved_subtitle_tracks_for_encode(
                config, list(_resolve_source_layout(config).sources))
            if complete:
                config = dataclasses.replace(config, subtitle_tracks=subtitles)
        try:
            return planned_substitution(config, chosen)
        except ValueError:
            return config  # piste absente du plan : signalée par la validation

    def _with_inspected_p7(self, config: EncodeConfig) -> EncodeConfig:
        """Configuration prévue pour les vidéos Blu-ray dont l'inspection a signalé le couple Dolby Vision."""
        return self._with_planned_p7(
            config, lambda video: video.bluray_dolby_vision_pair and self._requests_bluray_layers(config, video))

    def _requests_bluray_layers(self, config: EncodeConfig, video: VideoEncodeSettings) -> bool:
        """Vidéo d'une playlist Blu-ray à lire en P7 si la playlist porte un couple (détection à la préparation)."""
        from core.bluray import is_bluray_playlist

        return self._needs_bluray_layers(video) and is_bluray_playlist(self._video_source_from_settings(config, video))

    def _prepare_bluray_dolby_vision(
        self, config: EncodeConfig, work_dir: Path, signals: TaskSignals | None,
    ) -> EncodeConfig:
        """Playlists Blu-ray Dolby Vision lues une seule fois (lot A3) : P7, BL brute (D6), audio et sous-titres que
        l'encodage y lit, réunis dans ``p7.mkv`` sur la chronologie de la playlist ; configuration substituée.

        Couples détectés d'abord (tous, avant toute lecture). Couple annoncé par l'inspection mais introuvable ici
        (dovi_tool en échec…) : refus, jamais une sortie HDR10 seule à la place.
        """
        from core.bluray_p7.confirm import PassCheckError
        from core.bluray_p7.prepare import inspect_playlist, prepare_bluray_playlist
        from core.bluray_p7.progress import throttled
        from core.i18n import translate_text
        from core.workflows.encode.bluray_p7 import (
            EncodePlaylistArtifact, explicit_references, plan_playlists, substitute,
        )
        from core.workflows.remux_bluray_dovi import playlist_key

        cancel_event = signals._cancel_event if signals is not None else None
        pairs: dict[Path, tuple[BluRayDolbyVision | None, float]] = {}
        retained_pairs: dict = {}
        for video in self._video_tracks(config):
            source = self._video_source_from_settings(config, video)
            stream_index = self._video_stream_from_settings(video)
            requests_dovi = video.copy_dv or video.bake_dovi_fel or _generates_hdr10plus(video)
            if video.bluray_base_only and requests_dovi:
                raise EncodeError(
                    f"{source.name} : les options Dolby Vision exigent la piste P7 complète, "
                    "base et couche d’amélioration."
                )
            if not self._requests_bluray_layers(config, video):
                continue
            self._check_cancelled(signals)
            if source not in pairs:
                pairs[source] = self._bluray_dolby_vision_pair(source, signals)
            pair = pairs[source][0]
            if pair is not None and pair.base_index != stream_index:
                pair = None
            if pair is None and video.bluray_dolby_vision_pair:
                raise EncodeError(
                    f"{source.name} : couple Dolby Vision Blu-ray reconnu à l'inspection mais introuvable à la "
                    "préparation (dovi_tool indisponible ou en échec ?) ; P7 non reconstituée. Vérifiez dovi_tool "
                    "ou choisissez « Remux HDR10, base seule »."
                )
            if pair is not None:
                if retained_pairs.setdefault(playlist_key(source), (source, pair))[1] != pair:
                    raise EncodeError(f"Deux vidéos Dolby Vision différentes retenues dans {source.name}.")
        if not retained_pairs:
            return config
        for video in self._video_tracks(config):
            source = self._video_source_from_settings(config, video)
            found = retained_pairs.get(playlist_key(source))
            if found is not None and self._video_stream_from_settings(video) != found[1].base_index:
                # EL physique ou autre vidéo du titre : la P7 contient déjà l'EL (D6), aucune relecture du disque.
                raise EncodeError(f"Vidéo supplémentaire de {source.name} retenue avec la P7 : non prise en charge ; "
                                  "retirez-la ou choisissez « Remux HDR10, base seule ».")

        # Références explicites : chaque piste audio nomme sa source ; copie générique des sous-titres résolue (une
        # liste explicite est gardée telle quelle, doublons et identifiants de ligne compris).
        subtitles = list(config.subtitle_tracks)
        if config.copy_subtitles and not subtitles:
            subtitles, complete = self._resolved_subtitle_tracks_for_encode(
                config, list(_resolve_source_layout(config).sources))
            if not complete:
                raise EncodeError(translate_text(
                    "Sous-titres des sources illisibles : impossible de préparer la vidéo Dolby Vision."))
        config = explicit_references(config, subtitles)

        cancelled = cancel_event.is_set if cancel_event is not None else (lambda: False)
        artifacts = {}
        advance_ms = 0
        for rank, plan in enumerate(plan_playlists(config, retained_pairs)):
            kind = f"P7 {plan.pair.el_type}" if plan.pair.el_type else "P7"
            self.log_message.emit("INFO", f"Préparation Dolby Vision {kind} : {plan.source.name}")
            try:
                inventory = inspect_playlist(plan.source, work_dir / f"bluray-dovi-{rank}-sondage",
                                             ffmpeg=self._ffmpeg, ffprobe=self._ffprobe_path(), cancelled=cancelled,
                                             warn=lambda message: self.log_message.emit("WARN", message))
                self._check_inspected_streams(config, plan, inventory)
                prepared = prepare_bluray_playlist(
                    plan.source, plan.pair, work_dir / f"bluray-dovi-{rank}", retained=plan.retained,
                    raw_base=plan.raw_base,
                    expected_signatures={index: entry.signature for index, entry in inventory.items()},
                    ffmpeg=self._ffmpeg, ffprobe=self._ffprobe_path(),
                    cancelled=cancelled, warn=lambda message: self.log_message.emit("WARN", message),
                    progress=None if signals is None else throttled(
                        signals.progress.emit,
                        started=lambda phase: self.log_message.emit("INFO", f"Blu-ray P7 : {phase}…")))
            except TaskCancelledError:
                raise
            except (PassCheckError, ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
                if isinstance(exc, EncodeError):
                    raise
                raise EncodeError(f"Préparation Dolby Vision de {plan.source.name} impossible : {exc}") from exc
            self._check_cancelled(signals)
            self._require_video_first(prepared.path, plan.source, signals)
            if prepared.advance_ms and self._depends_on_playlist_timeline(config, plan.source):
                # Images vidéo antérieures au départ de la playlist : l'artefact la suit avec cette avance ; d'autres
                # fichiers ou des calibrations, placés sur la playlist, seraient décalés d'autant.
                raise EncodeError(translate_text(
                    "{name} : vidéo Dolby Vision en avance de {ms} ms sur la lecture de la playlist ; encodage avec "
                    "d'autres fichiers ou des calibrations non pris en charge. Remuxez d'abord la playlist, puis "
                    "encodez le remux.", name=plan.source.name, ms=prepared.advance_ms))
            advance_ms = max(advance_ms, prepared.advance_ms)
            artifacts[playlist_key(plan.source)] = (plan, EncodePlaylistArtifact(
                prepared.path, dict(prepared.tracks), prepared.raw_base_track,
                self._prepared_p7_el_type(prepared.path, plan.pair, signals), prepared.advance_ms))
        try:
            substituted = substitute(config, artifacts)
        except ValueError as exc:
            raise EncodeError(str(exc)) from exc
        if advance_ms and substituted.chapter_overrides:
            # Artefact en avance sur la playlist (job sans autre fichier ni calibration) : chapitres personnalisés,
            # placés sur la playlist, décalés d'autant.
            substituted = dataclasses.replace(substituted, chapter_overrides=[
                dataclasses.replace(chapter, timecode_s=chapter.timecode_s + advance_ms / 1000)
                if dataclasses.is_dataclass(chapter) else chapter
                for chapter in substituted.chapter_overrides])
        from core.workflows.encode.line_aliases import split_duplicate_lines

        # Réglages effectifs des lignes (délai propre prioritaire) : ceux que le muxage appliquera.
        # Sous-titres convertis ou retouchés écartés : réécrits, donc coupés à zéro par la réécriture.
        rewritten = substituted.subtitle_conversions.keys() | substituted.subtitle_edits.keys()
        effective = split_duplicate_lines(dataclasses.replace(
            substituted, subtitle_conversions={}, subtitle_edits={}, track_time_offsets=[
                offset for offset in substituted.track_time_offsets if offset.track_entry_id not in rewritten],
        ), lambda _path, _count: None)
        errors = self._p7_subtitle_shift_errors(
            effective, [artifact.path for _plan, artifact in artifacts.values()],
            self.select_mux_backend(substituted).selected, signals)
        if errors:
            raise EncodeError("\n".join(errors))
        return substituted

    def _with_split_lines(self, config: EncodeConfig, alias: Callable[[Path, int], Path | None]) -> EncodeConfig:
        """Lignes du même flux (occurrences, clones, copies BACKUP) : chacune son chemin, ses réglages. Copie générique
        des sous-titres figée d'abord sur les sources d'origine (un alias n'en ajoute aucune)."""
        from core.workflows.encode.line_aliases import duplicate_lines, split_duplicate_lines

        if duplicate_lines(config) and config.copy_subtitles and not config.subtitle_tracks:
            subtitles, complete = self._resolved_subtitle_tracks_for_encode(
                config, list(_resolve_source_layout(config).sources))
            if complete:
                config = dataclasses.replace(config, subtitle_tracks=subtitles)
        return split_duplicate_lines(config, alias)

    def prepare_dovi_sources(
        self,
        config: EncodeConfig,
        *,
        work_dir: Path,
        signals: TaskSignals | None = None,
        complete_rpu: bool = True,
    ) -> EncodeConfig:
        """Préparation Dolby Vision au lancement (thread de travail).

        Repli dovi_tool du sous-profil et sonde de la conversion P5 native NVEncC,
        puis revalidation complète de la configuration et du routage effectifs
        (une découverte tardive ou un repli pipe peut rendre le job invalide :
        multipiste P5, cadence variable…) avant toute écriture lourde ; enfin RPU
        de la source extrait une fois (copie DV : mode 0 ; P5 : converti en P8.1,
        HDR10 statique estimé) et complété des images qui n'en portent pas
        (``complete_rpu``, sans objet pour les aperçus image).
        """
        config = self._prepare_bluray_dolby_vision(config, work_dir, signals)
        config = self._prepare_raw_copies(config, work_dir, signals)
        from core.workflows.encode.line_aliases import work_dir_alias

        config = self._with_split_lines(config, work_dir_alias(
            work_dir, warn=lambda message: self.log_message.emit("WARN", message)))
        config = self.resolve_dovi_sources(config, allow_tool_fallback=True, signals=signals)
        primary = self._primary_video_settings(config)
        if primary.p5_to_hdr10 and _is_nvencc_codec_runtime(primary.codec):
            self._ensure_nvencc_p5_probe(work_dir)
        errors = self.validate(config)
        if errors:
            raise EncodeError("\n".join(errors))
        dovi_bin = self._bins.get("dovi_tool") or "dovi_tool"

        def run(cmd: list[str]) -> object:
            self._check_cancelled(signals)
            return self._runner._run_cmd(
                cmd,
                cwd=work_dir,
                label="dovi-p5",
                progress_cb=(signals.progress.emit if signals is not None else None),
                signals=signals,
            )

        def run_capture(cmd: list[str]) -> str:
            """Lecture dovi_tool (résumé, trame, export L9) : processus annulable, sortie non journalisée."""
            self._check_cancelled(signals)
            try:
                return self._runner._run_cmd(cmd, cwd=work_dir, label="dovi-rpu-info", signals=signals)
            except CommandError as exc:
                # Lecture impossible : estimation par défaut, avertie (comportement tolérant inchangé).
                return exc.stderr or ""

        tracks = self._video_tracks(config)
        resolved: list[VideoEncodeSettings] = []
        changed = False
        from core.fel.engine import FelEngine
        from core.fel.preparation import prepare_fel
        fel_engine: FelEngine | None = None

        def load_fel_engine() -> FelEngine:
            nonlocal fel_engine
            if fel_engine is None:
                fel_engine = FelEngine.installed()
            return fel_engine

        for index, video in enumerate(tracks, start=1):
            if complete_rpu:
                prepared_rpu = self._prepare_source_rpu(config, video, index=index, work_dir=work_dir, run=run,
                                                        signals=signals)
                changed = changed or prepared_rpu is not video
                video = prepared_rpu
            needs_static = bool(
                video.inject_hdr_meta
                and not video.tonemap_to_sdr
                and supports_hdr_output(video.codec)
                and not str(video.static_hdr_metadata_analysis_request or "").strip()
                and (not video.master_display.strip() or not video.max_cll.strip())
            )
            prepared_fel = prepare_fel(
                video, source=self._video_source_from_settings(config, video), work_dir=work_dir, index=index,
                ffmpeg=self._ffmpeg, dovi=dovi_bin, threads=max(1, self._ffmpeg_threads), run=run, capture=run_capture,
                ffprobe=self._ffprobe_path(),
                cancelled=(signals._cancel_event.is_set if signals is not None else lambda: False),
                log=self.log_message.emit,
                engine_loader=load_fel_engine,
                source_rpu=video.source_rpu_path,
            )
            changed = changed or prepared_fel is not video
            video = prepared_fel

            def with_generated_hdr10plus(video: VideoEncodeSettings, index: int = index) -> VideoEncodeSettings:
                """HDR10+ généré préparé en dernier (méthode selon le FEL retenu, RPU P5 réutilisé)."""
                if not complete_rpu:
                    return video
                return self.prepare_generated_hdr10plus(config, video, index=index, work_dir=work_dir, run=run,
                                                        signals=signals, engine_loader=load_fel_engine)

            if not video.p5_to_hdr10 or not (video.copy_dv or needs_static):
                generated = with_generated_hdr10plus(
                    self._prepare_restore_statistics(video, work_dir=work_dir, index=index))
                changed = changed or generated is not video
                resolved.append(generated)
                continue
            from core.workflows.encode.runtime.dovi_geometry import extract_dovi_rpu

            rpu = work_dir / f"p5_rpu_{index}.bin"
            self.log_message.emit("INFO", f"Piste vidéo #{index} — extraction du RPU P5 (converti en P8.1)…")
            extract_dovi_rpu(
                source=self._video_source_from_settings(config, video),
                stream_index=self._video_stream_from_settings(video),
                ffmpeg_bin=self._ffmpeg,
                dovi_tool_bin=dovi_bin,
                output_rpu=rpu,
                run_cmd=run,
                mode="3",
            )
            if complete_rpu and video.copy_dv:
                rpu = self._complete_source_rpu(
                    config, video, rpu, index=index, run=run, signals=signals,
                    source=self._video_source_from_settings(config, video),
                )
            updates: dict[str, Any] = {"p5_rpu_path": rpu if video.copy_dv else None}
            if needs_static:
                # Seuls les champs vides sont complétés ; une saisie n'est jamais écrasée.
                estimate = _estimate_static_hdr_from_rpu(
                    dovi_bin, rpu, run_capture, check_cancelled=lambda: self._check_cancelled(signals),
                )
                estimated: list[str] = []
                if not video.master_display.strip():
                    updates.update(
                        master_display=estimate.master_display,
                        static_hdr_metadata_source="rpu_estimate",
                        static_hdr_metadata_confidence=estimate.describe_master_display(),
                    )
                    estimated.append(f"Master Display {estimate.master_display} ({estimate.describe_master_display()})")
                if not video.max_cll.strip() and estimate.max_cll:
                    updates.update(max_cll=estimate.max_cll, static_hdr_light_level_source="rpu_estimate")
                    estimated.append(f"MaxCLL/MaxFALL {estimate.max_cll} ({estimate.describe_light_levels()})")
                if estimated:
                    self.log_message.emit(
                        "WARN",
                        f"Piste vidéo #{index} — HDR10 statique estimé depuis les métadonnées du RPU : "
                        + " ; ".join(estimated) + ".",
                    )
                for warning in estimate.warnings:
                    self.log_message.emit("WARN", f"Piste vidéo #{index} — {warning}")
            # Mesure posée après l'estimation du RPU P5 : elle la remplace au lieu d'être écrasée par elle.
            resolved.append(with_generated_hdr10plus(self._prepare_restore_statistics(
                dataclasses.replace(video, **updates), work_dir=work_dir, index=index)))
            changed = True
        if changed:
            config = dataclasses.replace(config, video=resolved[0], video_tracks=resolved)
        errors = self.validate(config)
        if errors:
            raise EncodeError("\n".join(errors))
        return config

    def prepare_generated_hdr10plus(
        self, config: EncodeConfig, video: VideoEncodeSettings, *, index: int, work_dir: Path,
        run: Callable[[list[str]], object], signals: TaskSignals | None,
        engine_loader: Callable[[], Any] | None = None,
    ) -> VideoEncodeSettings:
        """HDR10+ généré depuis le Dolby Vision : méthode (``resolve_generation_method``), puis JSON indexé sur les
        images de la source (mesure de l'image, sinon L1 du RPU) ; statistiques FEL : JSON écrit après l'encodage.

        Appelé à la préparation et par les reprises sur le BL après un échec FEL (méthode réévaluée).
        Annulation : ``TaskCancelledError`` (jamais de repli L1) ; ni mesure ni L1 : ``EncodeError``.
        """
        if not _generates_hdr10plus(video):
            return video
        from core.fel.engine import FelCancelled, FelError, measure_supported
        from core.hdr10plus_generation import (
            METHOD_FEL_STATISTICS,
            METHOD_L1,
            METHOD_MEASURE_RECONSTRUCTED,
            GenerationError,
            l1_statistics,
            measured_statistics,
            resolve_generation_method,
            write_generated,
        )
        from core.hdr_inspection.cache import InspectionCache
        from core.hdr_inspection.measure import MeasurementError
        from core.workflows.encode.hdr10plus_output import hevc_output

        prefix = f"Piste vidéo #{index} — "
        cancel_event = signals._cancel_event if signals is not None else threading.Event()
        engine: Any = None
        try:
            from core.fel.engine import FelEngine

            engine = engine_loader() if engine_loader is not None else FelEngine.installed()
        except Exception:  # noqa: BLE001 — extension absente ou illisible : repli L1 annoncé
            engine = None
        layers = frozenset(layer for layer in ("base", "reconstructed")
                           if engine is not None and measure_supported(engine, layer))
        fel = video.fel_context
        choice = resolve_generation_method(
            sub_profile=_sub_profile_from_value(video.dovi_source_profile), fel_bake=fel is not None,
            fel_statistics=fel is not None and fel.statistics is not None, hevc_output=hevc_output(video),
            measure_layers=layers)
        self.log_message.emit("WARN" if choice.approximate else "INFO",
                              prefix + f"HDR10+ généré depuis le Dolby Vision : {choice.reason}.")
        if choice.method == METHOD_FEL_STATISTICS:
            return dataclasses.replace(video, generated_hdr10plus_json=None, hdr10plus_generation_method=choice.method)
        source = self._video_source_from_settings(config, video)
        stream = self._video_stream_from_settings(video)
        # Dossier propre à cette génération : reprises de pistes en parallèle sans fichier commun.
        own_dir = Path(tempfile.mkdtemp(prefix=f"hdr10plus_{index}_", dir=str(work_dir)))
        output = own_dir / f"generated_hdr10plus_{index}.json"
        method = choice.method
        statistics = None
        try:
            if method != METHOD_L1:
                layer = "reconstructed" if method == METHOD_MEASURE_RECONSTRUCTED else "base"
                guard = self._frame_count_guard(signals)
                counts: dict[bool, int | None] = {}

                def source_frames(exact: bool) -> int | None:
                    """Images de la source (compte rapide, sinon exact), lues une fois chacune."""
                    if exact not in counts:
                        counts[exact] = guard.source_frame_count(source, stream, exact=exact)
                        if signals is not None and signals._cancel_event.is_set():
                            raise TaskCancelledError()
                    return counts[exact]

                total = source_frames(False) or 0
                step = max(1, total // 20) if total else 10000

                def progress(frames: int) -> None:
                    if frames % step < 1 or frames == total:
                        self.log_message.emit("INFO", prefix + "Mesure de l'image pour le HDR10+ : "
                                              + (f"{frames}/{total} images" if total else f"{frames} images"))

                cache = (InspectionCache(self._measurement_cache_dir)
                         if self._measurement_cache_dir is not None else None)
                try:
                    statistics, origin = measured_statistics(
                        engine, source, stream, own_dir, layer=layer, threads=max(2, self._ffmpeg_threads),
                        progress=progress, cancel=cancel_event, cache=cache,
                        cache_write=video.hdr10plus_generation_cache_write,
                        device=video.fel_device if layer == "reconstructed" else "auto",
                        precision=video.fel_precision if layer == "reconstructed" else "fast",
                        source_frames=source_frames,
                        log=lambda level, message: self.log_message.emit(level, prefix + message))
                    self.log_message.emit("INFO", prefix + f"Mesure de l'image pour le HDR10+ : {origin}.")
                except FelCancelled as exc:
                    raise TaskCancelledError() from exc  # annulation du plugin : jamais de repli L1
                except (FelError, MeasurementError, GenerationError, OSError, RuntimeError) as exc:
                    if cancel_event.is_set() or isinstance(exc, (InterruptedError, TaskCancelledError)):
                        raise TaskCancelledError() from exc
                    self.log_message.emit("WARN", prefix + f"Mesure de l'image impossible ({exc}) : HDR10+ estimé "
                                          "depuis le L1 du RPU (approximatif).")
                    method = METHOD_L1
            if method == METHOD_L1:
                statistics = l1_statistics(
                    self._generation_rpu(config, video, index=index, work_dir=own_dir, run=run, signals=signals),
                    dovi_tool_bin=self._bins.get("dovi_tool") or "dovi_tool", run_cmd=run, work_dir=own_dir,
                    cancelled=cancel_event.is_set)
            assert statistics is not None
            generated = write_generated(statistics, output, method, cancelled=cancel_event.is_set)
        except (FelCancelled, InterruptedError) as exc:
            raise TaskCancelledError() from exc
        except GenerationError as exc:
            self._check_cancelled(signals)
            raise EncodeError(prefix + str(exc)) from exc
        self.log_message.emit("INFO", prefix + f"HDR10+ généré : {generated.summary}.")
        return dataclasses.replace(video, generated_hdr10plus_json=output, hdr10plus_generation_method=method)

    def _regenerate_hdr10plus(self, config: EncodeConfig, video: VideoEncodeSettings, index: int, work_dir: Path,
                              signals: TaskSignals | None) -> VideoEncodeSettings:
        """HDR10+ généré refait pour une reprise sur le BL (méthode FEL caduque) : mesure de la BL ou L1."""
        def run(cmd: list[str]) -> object:
            self._check_cancelled(signals)
            return self._runner._run_cmd(cmd, cwd=work_dir, label="hdr10plus-generation",
                                         progress_cb=(signals.progress.emit if signals is not None else None),
                                         signals=signals)

        return self.prepare_generated_hdr10plus(config, video, index=index, work_dir=work_dir, run=run,
                                                signals=signals)

    def _generation_rpu(
        self, config: EncodeConfig, video: VideoEncodeSettings, *, index: int, work_dir: Path,
        run: Callable[[list[str]], object], signals: TaskSignals | None,
    ) -> Path:
        """RPU d'origine (mode 0) complété aux rangs des images sans RPU, pour le L1 : celui de la préparation s'il
        existe (copie DV réencodée), sinon extrait ici, sans réinjection."""
        # RPU P5 converti en P8.1 (mode 3) : L1 inchangé, déjà complété à la préparation.
        for prepared in (video.source_rpu_path, video.p5_rpu_path):
            if prepared is not None and Path(prepared).is_file():
                return Path(prepared)
        from core.workflows.encode.runtime.dovi_geometry import extract_dovi_rpu

        source = self._video_source_from_settings(config, video)
        rpu = work_dir / f"hdr10plus_rpu_{index}.bin"
        self.log_message.emit("INFO", f"Piste vidéo #{index} — extraction du RPU Dolby Vision (L1 du HDR10+)…")
        extract_dovi_rpu(
            source=source, stream_index=self._video_stream_from_settings(video), ffmpeg_bin=self._ffmpeg,
            dovi_tool_bin=self._bins.get("dovi_tool") or "dovi_tool", output_rpu=rpu,
            run_cmd=run, mode="0",
        )
        return self._complete_source_rpu(config, video, rpu, index=index, run=run, signals=signals, source=source)

    def _prepare_source_rpu(
        self, config: EncodeConfig, video: VideoEncodeSettings, *, index: int, work_dir: Path,
        run: Callable[[list[str]], object], signals: TaskSignals | None,
    ) -> VideoEncodeSettings:
        """RPU de la source (mode 0) extrait une fois pour toute copie Dolby Vision réencodée, puis complété.

        P5 : RPU converti à part (``p5_rpu_path``). Copie vidéo : RPU d'origine conservé dans le flux.
        """
        if (not video.copy_dv or str(video.codec or "copy").strip().lower() == "copy" or video.p5_to_hdr10
                or not str(video.dovi_source_profile or "").strip()):
            return video
        from core.workflows.encode.runtime.dovi_geometry import extract_dovi_rpu

        source = self._video_source_from_settings(config, video)
        rpu = work_dir / f"source_rpu_{index}.bin"
        self.log_message.emit("INFO", f"Piste vidéo #{index} — extraction du RPU Dolby Vision de la source…")
        extract_dovi_rpu(
            source=source, stream_index=self._video_stream_from_settings(video), ffmpeg_bin=self._ffmpeg,
            dovi_tool_bin=self._bins.get("dovi_tool") or "dovi_tool", output_rpu=rpu,
            run_cmd=run, mode="0",
        )
        rpu = self._complete_source_rpu(config, video, rpu, index=index, run=run, signals=signals, source=source)
        return dataclasses.replace(video, source_rpu_path=rpu)

    def _complete_source_rpu(
        self, config: EncodeConfig, video: VideoEncodeSettings, rpu: Path, *, index: int,
        run: Callable[[list[str]], object], signals: TaskSignals | None, source: Path,
    ) -> Path:
        """Images sans RPU : RPU précédent répété (image unique ou fin de flux), sinon refus avant l'encodage.

        Le refus passe par la dérogation de l'audit (``accept_validation_override``) : acceptée, le RPU
        reste incomplet et les contrôles de fin d'encodage appliquent la même décision.
        """
        from core.fel.preparation import requested as fel_requested
        from core.i18n import translate_text
        from core.workflows.common.validation_override import accept_validation_override
        from core.workflows.encode.runtime.dovi_rpu_gaps import fill_rpu_gaps, gap_refusal, scan_rpu_gaps

        guard = self._frame_count_guard()
        stream = self._video_stream_from_settings(video)
        rpu_frames = guard.rpu_frame_count(rpu)
        if rpu_frames is None:
            return rpu
        # Compte rapide (index, statistiques) ; le compte exact n'est cherché qu'en cas d'écart.
        video_frames = guard.source_frame_count(source, stream)
        if video_frames is None or rpu_frames >= video_frames:
            return rpu
        prefix = f"Piste vidéo #{index} — "
        if source.suffix.lower() == ".mkv":
            self.log_message.emit(
                "INFO", prefix + f"RPU Dolby Vision : {rpu_frames} trames pour {video_frames} images annoncées par le "
                "conteneur : recherche des images sans RPU (lecture complète de la piste)…")
            try:
                gaps = scan_rpu_gaps(source, stream,
                                     cancelled=(signals._cancel_event.is_set if signals is not None else None))
            except InterruptedError:
                raise TaskCancelledError() from None
            self._check_cancelled(signals)
            video_frames = gaps.frames  # compte exact : un bloc par image
            if rpu_frames >= video_frames:
                self.log_message.emit("INFO", prefix + f"RPU Dolby Vision complet : {video_frames} images relevées.")
                return rpu
            missing = video_frames - rpu_frames
            if len(gaps.missing) != missing:
                reason = f"{len(gaps.missing)} image(s) sans RPU relevée(s), {missing} attendue(s)"
            else:
                reason = gap_refusal(gaps, fel=fel_requested(video))
            if not reason:
                completed = rpu.with_name(f"{rpu.stem}.complete.bin")
                fill_rpu_gaps(dovi_tool_bin=self._bins.get("dovi_tool") or "dovi_tool", rpu_input=rpu,
                              output_rpu=completed, positions=gaps.missing, run_cmd=run)
                if guard.rpu_frame_count(completed) == video_frames:
                    ranks = ", ".join(str(rank) for rank in gaps.missing[:8])
                    self.log_message.emit(
                        "WARN", prefix + f"{missing} image(s) de la source sans RPU (rang d'affichage {ranks}"
                        f"{', fin du flux' if gaps.trailing else ''}) : RPU de l'image précédente répété, comme "
                        "le garde un lecteur Dolby Vision.")
                    return completed
                reason = "complément du RPU incohérent"
        else:
            video_frames = guard.source_frame_count(source, stream, exact=True) or video_frames
            if rpu_frames >= video_frames:
                return rpu
            missing = video_frames - rpu_frames
            reason = "images sans RPU localisables seulement dans un MKV"
        message = (f"RPU Dolby Vision plus court que la vidéo ({rpu_frames} trames de RPU pour {video_frames} "
                   f"images, {missing} manquante(s)) : {reason}.")
        if accept_validation_override(
            self._validation_override_for(config), rpu, translate_text("Audit trames : {detail}", detail=message),
            (signals._cancel_event.is_set if signals is not None else lambda: False),
            lambda text: self.log_message.emit("WARN", prefix + text),
        ):
            return rpu
        self._check_cancelled(signals)
        raise EncodeError(prefix + message)

    def _stream_is_vfr(self, source: Path, stream_index: int) -> bool:
        """Cadence variable ou trou du flux ``stream_index``.

        FFprobe (r ≠ avg), puis compte d'images face à la durée. « VFR » de MediaInfo (à tort sur des statistiques
        recopiées d'un fichier coupé) ou compte non mesuré : vrais horodatages de trois passages.
        """
        source, stream_index = Path(source), int(stream_index)
        stream = self._stream_info(source, stream_index)
        rates = []
        for name in ("r_frame_rate", "avg_frame_rate"):
            try:
                value = float(Fraction(str(stream.get(name) or "0")))
            except (ValueError, ZeroDivisionError):
                value = 0.0
            rates.append(value)
        if all(rate > 0 for rate in rates) and abs(rates[0] - rates[1]) / max(rates) > 0.001:
            return True
        cache: dict[tuple, bool] = self.__dict__.setdefault("_stream_is_vfr_cache", {})
        signature = self._source_cache_key(source)
        key = (signature, stream_index, self._ffprobe_path(), self._bins.get("mediainfo"))
        if signature is not None and key in cache:
            return cache[key]
        track = self._load_mediainfo_video_track(source, stream_index) or {}
        count = str(track.get("FrameCount") or "")
        measured = _frame_count_is_measured(source, stream)
        irregular = measured and _frames_are_missing(stream, int(count) if count.isdigit() else None)
        # ``FrameRate_Mode_Original`` ignoré : VFR (horodatage du conteneur) sur bien des flux Matroska réguliers.
        declared = str(track.get("FrameRate_Mode") or "").strip().lower() in {"vfr", "variable"}
        if not irregular and (declared or not measured):
            regular = _sampled_cadence_is_regular(
                self._ffprobe_path(), source, stream, duration_s=self._stream_duration_s(source, stream_index, 0.0),
                cancel_event=self._probe_cancel_event,
            )
            irregular = declared if regular is None else not regular
        if signature is not None:
            cache[key] = irregular
        return irregular

    def _frame_count_guard(self, signals: TaskSignals | None = None) -> _FrameCountGuard:
        """Garde de comptage ; ``signals`` : sondes enregistrées auprès du job, arrêtées par « Annuler »."""
        run_command = None
        if signals is not None:
            def check() -> None:
                if signals._cancel_event.is_set():
                    raise TaskCancelledError()

            def run_command(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
                return run_cancellable_capture(
                    cmd, cancel_cb=signals._cancel_event.is_set, check_cancelled=check,
                    on_start=signals._register_proc, on_end=signals._unregister_proc, **kwargs)
        return _FrameCountGuard(
            mediainfo_bin=self._bins.get("mediainfo") or "mediainfo",
            ffprobe_bin=self._ffprobe_path(),
            dovi_tool_bin=self._bins.get("dovi_tool") or "dovi_tool",
            run_command=run_command,
        )

    def _check_external_rpu(self, source: Path, stream_index: int, rpu_bin: Path) -> int:
        """Garde stricte d'un RPU externe avant encodage NVEncC (trames retenues)."""
        return self._frame_count_guard().check_external_rpu(
            source=Path(source),
            stream_index=int(stream_index),
            rpu_bin=Path(rpu_bin),
            on_warn=lambda message: self.log_message.emit("WARN", message),
            on_info=lambda message: self.log_message.emit("INFO", message),
        )

    def _dovi_multi_track_errors(self, config: EncodeConfig) -> list[str]:
        """Plusieurs pistes vidéo : routages DoVi réservés au chemin mono-piste refusés.

        Le pipeline multi-pistes ne convertit ni P7 (EL) ni P5 (base IPT) et ne
        normalise pas les pistes Copy : la sortie serait invalide.
        """
        videos = self._video_tracks(config)
        if len(videos) < 2:
            return []
        errors: list[str] = []
        for index, video in enumerate(videos, start=1):
            if not video.copy_dv:
                continue
            if video.codec == "copy":
                if str(video.dovi_profile or "0").strip() == "2":
                    errors.append(
                        f"Piste vidéo #{index} — « Normaliser en P8.1 » n'est pas appliqué en copie "
                        "quand le job contient plusieurs pistes vidéo. Traitez cette piste seule."
                    )
                continue
            sub_profile = self._dovi_sub_profile(
                self._video_source_from_settings(config, video),
                self._video_stream_from_settings(video),
            )
            if sub_profile.needs_p8_conversion:
                errors.append(
                    f"Piste vidéo #{index} — Dolby Vision {sub_profile.label} : la conversion P8.1 "
                    "n'est disponible qu'avec une seule piste vidéo. Traitez cette piste seule."
                )
        return errors

    def config_warnings(self, config: EncodeConfig) -> list[str]:
        """Avertissements non bloquants, journalisés au lancement (paramètres avancés, HDR)."""
        messages = self.extra_params_warnings(config)
        for index, video in enumerate(self._video_tracks(config), start=1):
            messages.extend(f"Piste vidéo #{index} — {warning}" for warning in _hdr_warnings(video))
            source = self._video_source_from_settings(config, video)
            if (video.copy_dv and video.codec != "copy" and source.suffix.lower() in RAW_HEVC_SUFFIXES
                    and _sub_profile_from_value(video.dovi_source_profile) is _DoviSubProfile.UNKNOWN):
                messages.append(f"Piste vidéo #{index} — Dolby Vision profil 8 : {source.name} n'indique pas la courbe "
                                "de son image de base (PQ ou HLG) ; image traitée en PQ, sortie en profil 8.1.")
            if video.codec == "copy" and video.copied_dovi_unsignalled:
                messages.append(f"Piste vidéo #{index} — Dolby Vision copié tel quel mais non signalé dans la sortie : "
                                f"son profil n'est pas identifiable dans {source.name}.")
            _preset_error, preset_warning = _preset_problem(video)
            if preset_warning:
                messages.append(f"Piste vidéo #{index} — {preset_warning}")
            messages.extend(f"Piste vidéo #{index} — {warning}" for warning in self._manual_input_warnings(config, video))
            if video.interpolates() and self._rife_bin:
                fallback = _model_fallback_warning(video.interpolation.quality, str(shutil.which(self._rife_bin) or self._rife_bin),
                                                   self._probe_cancel_event)
                if fallback:
                    messages.append(f"Piste vidéo #{index} — {fallback}")
            if self._nlmeans_reduces_depth(config, video):
                # nlmeans FFmpeg n'accepte que des formats 8 bits (conversion implicite) ; sans choix explicite, refusé
                # par ``_nlmeans_depth_errors``.
                messages.append(
                    f"Piste vidéo #{index} — NLMeans processeur (FFmpeg) ne traite que le 8 bits : source "
                    f"{_source_depth_label(video)} réduite à 8 bits avant le débruitage "
                    "(risque de banding, surtout en HDR)."
                )
            if video.nlmeans_vulkan and video.filters.nlmeans_enabled and self.vulkan_capability().kind != "discrete":
                messages.append(
                    f"Piste vidéo #{index} — NLMeans sur le GPU intégré ({self.vulkan_capability().device}) : 10 bits "
                    "conservés, mais plus lent que le filtre processeur."
                )
            left = self._untouched_faces_reason(config, video)
            if left:
                messages.append(f"Piste vidéo #{index} — « Améliorer les visages » sans effet : {left}.")
            if video.restores() and _resolve_output_bit_depth(video) == 8:
                # Grain retiré : les dégradés ne sont plus tramés par la source (D-h).
                name = "« Améliorer l'image »" if video.enhance else "MVO-R2"
                messages.append(
                    f"Piste vidéo #{index} — {name} avec une sortie 8 bits : tramage à la précision "
                    "8 bits appliqué par le moteur ; une sortie 10 bits limite le banding des dégradés."
                )
        messages.extend(f"Piste vidéo #{index} — {shortage.message}" for index, shortage in self.trt_shortages(config))
        messages.extend(self.size_target_warnings(config))
        return messages

    def _untouched_faces_reason(self, config: EncodeConfig, video: VideoEncodeSettings) -> str:
        """Raison pour laquelle les visages demandés resteront tels quels ("" : reconstruits, ou non demandés)."""
        if not (video.enhance and video.enhance_faces and self._rife_bin):
            return ""
        if not _rebuilds_faces(_rife_capabilities(str(shutil.which(self._rife_bin) or self._rife_bin), self._probe_cancel_event)):
            return "option absente du moteur vidéo MVO installé (à mettre à jour depuis la page Extensions)"
        choice = video.restoration.animation
        animated = choice == "on" or (choice == "auto" and self._is_animation(config, video))
        return "film d'animation, dont les visages sont laissés tels quels" if animated else ""

    def _manual_input_warnings(self, config: EncodeConfig, video: VideoEncodeSettings) -> list[str]:
        """Réduction à 8 bits avant un filtre et marquage couleur contraire à l'image (``depth_policy``)."""
        from core.workflows.encode.depth_policy import (
            contradictory_color_warnings, manual_format_warning, nvencc_reduction_warning)

        if video.codec == "copy":
            return []
        native = _is_nvencc_codec_runtime(video.codec) and not self._nvencc_filters_through_ffmpeg(config, video)
        found = [manual_format_warning(video), nvencc_reduction_warning(video, native=native)]
        if (video.extra_params or "").strip():
            image = self._interpolation_source(video, self._video_source_from_settings(config, video))
            found.extend(contradictory_color_warnings(video, image))
        return [warning for warning in found if warning]

    def _nvencc_filters_through_ffmpeg(self, config: EncodeConfig, video: VideoEncodeSettings) -> bool:
        """Piste NVEncC dont les images passent par FFmpeg (préfiltres, moteur vidéo, FEL, playlist, tone mapping,
        base IPT) : NVEncC n'exécute pas les filtres de l'onglet Video."""
        from core.fel.preparation import requested as fel_requested

        if _nvencc_requires_ffmpeg_filter_pipe(video) or fel_requested(video):
            return True
        try:
            single = dataclasses.replace(config, video=video, video_tracks=[video])
            return _nvencc_needs_ffmpeg_pipe(self._resolve_nvencc_input_routing(single), video)
        except EncodeError:
            return False

    def _nlmeans_reduces_depth(self, config: EncodeConfig, video: VideoEncodeSettings) -> bool:
        """NLMeans exécuté par le filtre processeur 8 bits de FFmpeg sur des images de plus de 8 bits, ou de profondeur
        inconnue (réduction possible)."""
        if (video.codec == "copy" or not video.filters.nlmeans_enabled or video.nlmeans_vulkan
                or (0 < video.source_bit_depth <= 8 and not video.p5_to_hdr10)):
            return False
        return not _is_nvencc_codec_runtime(video.codec) or self._nvencc_filters_through_ffmpeg(config, video)

    def _nlmeans_depth_errors(self, config: EncodeConfig) -> list[str]:
        """NLMeans d'une source de plus de 8 bits sans Vulkan utilisable : choix explicite exigé (jamais de réduction à
        8 bits décidée par Muxiveo)."""
        errors: list[str] = []
        for index, video in enumerate(self._video_tracks(config), start=1):
            if video.filters.nlmeans_on_cpu() or not self._nlmeans_reduces_depth(config, video):
                continue
            if _vulkan_filters_compatible(video, self._codec_domain_callbacks()):
                width, height = self._source_video_dimensions(
                    self._video_source_from_settings(config, video), stream_index=self._video_stream_from_settings(video),
                )
                reason = self.vulkan_capability().nlmeans_refusal(width, height, 10)
            else:
                reason = "filtres GPU occupés par l'encodeur choisi"
            errors.append(
                f"Piste vidéo #{index} — NLMeans sur une source {_source_depth_label(video)} : aucun GPU Vulkan "
                f"utilisable ({reason}), le filtre processeur réduirait l'image à 8 bits. Choisir « NLMeans processeur "
                "(8 bits) » (CLI : --denoise nlmeans-cpu) pour l'accepter, MVO-R2, ou désactiver le débruitage."
            )
        return errors

    def _is_animation(self, config: EncodeConfig, video: VideoEncodeSettings) -> bool:
        """Genre « Animation » : balise GENRE écrite en sortie (explicite, sinon des fichiers dont les balises sont recopiées),
        sinon celle de la source de la piste. Une balise vide n'est pas écrite : elle ne décide rien."""
        from core.media_info_fetcher import is_animation_genre
        from core.workflows.encode.planning.metadata_plan import container_tag_sources

        def genre(tags: object) -> str:
            pairs = tags.items() if isinstance(tags, dict) else ()
            return next((str(v).strip() for k, v in pairs if str(k).strip().upper() == "GENRE" and str(v).strip()), "")

        def file_genre(path: Path) -> str:
            fmt = (self._ffprobe_streams_payload(path) or {}).get("format")
            return genre(fmt.get("tags") if isinstance(fmt, dict) else None)

        files = [*container_tag_sources(config), self._video_source_from_settings(config, video)]
        return is_animation_genre(genre(config.tag_overrides) or next(filter(None, map(file_genre, files)), ""))

    def _raw_frame_rate(self, source: Path) -> str:
        """Cadence exacte d'un flux brut, d'après la durée de son premier paquet (« N/D ») ; "" si inconnue."""
        cache: dict[tuple, str] = self.__dict__.setdefault("_raw_frame_rate_cache", {})
        key = self._source_cache_key(source)
        if key is not None and key in cache:
            return cache[key]
        found = raw_frame_rate(source, self._ffprobe_path(), cancel_event=self._probe_cancel_event)
        if found is None:
            return ""
        if key is not None:
            cache[key] = str(found)
        return str(found)

    def resolve_source_color_transfer(self, config: EncodeConfig) -> EncodeConfig:
        """Renseigne transfert, profondeur et capacité matérielle depuis les sondes en cache."""
        from core.workflows.encode.domain.codecs import source_bit_depth_from_stream
        from core.workflows.encode.runtime.nvencc import detect_nvencc_10bit_codecs

        tracks = self._video_tracks(config)
        resolved: list[VideoEncodeSettings] = []
        changed = False
        for video in tracks:
            if video.codec == "copy" and not video.input_frame_rate:
                source = self._video_source_from_settings(config, video)
                rate = self._raw_frame_rate(source) if source.suffix.lower() in RAW_ANNEXB_SUFFIXES else ""
                if rate:
                    video = dataclasses.replace(video, input_frame_rate=rate)
                    changed = True
            if video.codec != "copy":
                updates: dict = {}
                if (
                    not video.source_color_transfer or not video.source_bit_depth
                    or not video.source_codec or not video.source_pix_fmt
                ):
                    payload = self._ffprobe_streams_payload(self._video_source_from_settings(config, video)) or {}
                    stream = next((s for s in self._ffprobe_stream_dicts(payload)
                                   if s.get("index") == self._video_stream_from_settings(video)), {})
                    if not video.source_color_transfer and stream.get("color_transfer"):
                        updates["source_color_transfer"] = str(stream["color_transfer"]).strip().lower()
                    if not video.source_bit_depth and (depth := source_bit_depth_from_stream(stream)):
                        updates["source_bit_depth"] = depth
                    if not video.source_codec and stream.get("codec_name"):
                        updates["source_codec"] = str(stream["codec_name"]).strip().lower()
                    if not video.source_pix_fmt and stream.get("pix_fmt"):
                        updates["source_pix_fmt"] = str(stream["pix_fmt"]).strip().lower()
                if video.codec == "nvencc_h264" and video.encoder_supports_10bit is None:
                    updates["encoder_supports_10bit"] = video.codec in detect_nvencc_10bit_codecs(self._nvencc_bin)
                # NLMeans 10 bits sur le GPU (Vulkan) quand le matériel et l'encodeur le permettent.
                capability = (
                    self.vulkan_capability()
                    if video.filters.nlmeans_enabled and not video.filters.nlmeans_on_cpu() and _vulkan_filters_compatible(video, self._codec_domain_callbacks())
                    else None
                )
                width = height = 0
                if capability is not None and capability.nlmeans:
                    width, height = self._source_video_dimensions(
                        self._video_source_from_settings(config, video),
                        stream_index=self._video_stream_from_settings(video),
                    )
                depth = 10 if video.p5_to_hdr10 else int(updates.get("source_bit_depth") or video.source_bit_depth or 0)
                if capability is not None and not capability.nlmeans_refusal(width, height, depth):
                    vulkan_updates = {
                        "nlmeans_vulkan": True,
                        "vulkan_device": str(capability.index),
                        "vulkan_parallelism": _vulkan_parallelism(width, height),
                    }
                else:
                    vulkan_updates = {"nlmeans_vulkan": False, "vulkan_device": "", "vulkan_parallelism": 1}
                updates.update({
                    key: value for key, value in vulkan_updates.items() if getattr(video, key) != value
                })
                if video.restores() and video.restoration.animation == "auto":
                    # Restauration Auto : contenu animé d'après le genre (fiche TMDB de la sortie, sinon la source).
                    animated = self._is_animation(config, video)
                    updates["restoration"] = dataclasses.replace(video.restoration, animation="on" if animated else "off")
                if updates:
                    video = dataclasses.replace(video, **updates)
                    changed = True
            resolved.append(video)
        from core.workflows.encode.catalog import NVENC_VIDEO_CODECS, VAAPI_VIDEO_CODECS
        from core.workflows.encode.domain.codecs import has_cpu_video_filter, resolve_output_bit_depth

        if any(
            v.codec in (NVENC_VIDEO_CODECS | VAAPI_VIDEO_CODECS)
            and v.source_bit_depth and v.source_bit_depth != resolve_output_bit_depth(v)
            and not has_cpu_video_filter(v) and not v.uses_engine()
            for v in resolved
        ):
            self._depth_conversion_filters()
        if not changed:
            return config
        return dataclasses.replace(config, video=resolved[0], video_tracks=resolved)

    def _stream_color_transfer(self, source: Path, stream_index: int) -> str:
        payload = self._ffprobe_streams_payload(Path(source)) or {}
        for stream in self._ffprobe_stream_dicts(payload):
            if stream.get("index") == stream_index:
                return str(stream.get("color_transfer") or "").strip().lower()
        return ""

    def extra_params_warnings(self, config: EncodeConfig) -> list[str]:
        """Paramètres avancés retirés (incompatibles) ou remplaçant l'onglet Video."""
        messages: list[str] = []
        for index, video in enumerate(self._video_tracks(config), start=1):
            if video.codec == "copy" or not (video.extra_params or "").strip():
                continue
            report = self._backend_for_codec(video.codec).extra_params_report(video)
            if report.removed:
                messages.append(
                    f"Piste vidéo #{index} — paramètres avancés ignorés (incompatibles avec le workflow) : "
                    + shlex.join(report.removed)
                )
            if report.overriding:
                messages.append(
                    f"Piste vidéo #{index} — paramètres avancés qui remplacent les réglages de l'onglet Video : "
                    + shlex.join(report.overriding)
                )
        return messages

    def _interpolation_validation_errors(self, config: EncodeConfig) -> list[str]:
        """Contrôles propres à l'interpolation RIFE (outil, cadence, entrelacement)."""
        errors: list[str] = []
        for video in self._video_tracks(config):
            settings = video.interpolation
            if not settings.enabled:
                continue
            if video.codec == "copy":
                errors.append("Interpolation d'images : impossible avec le codec vidéo COPY (réencodage requis).")
                continue
            source = self._video_source_from_settings(config, video)
            info = self._interpolation_source(video, source)
            if info.is_vfr and _outputs_dynamic_hdr(video):
                errors.append(
                    f"Interpolation d'images : {source.name} est à cadence variable (VFR) ou a des images manquantes. La copie "
                    "Dolby Vision / HDR10+ impose de conserver chaque trame, ce qui fausserait la durée : "
                    "désactiver la copie DoVi / HDR10+ (la cadence sera alors normalisée) ou l'interpolation."
                )
            if settings.target_fps:
                try:
                    target = Fraction(str(settings.target_fps))
                except (ValueError, ZeroDivisionError):
                    target = Fraction(0)
                try:
                    source_rate = Fraction(str(info.decode_rate)) if info.decode_rate else Fraction(0)
                except (ValueError, ZeroDivisionError):
                    source_rate = Fraction(0)
                if target <= 0:
                    errors.append(f"Interpolation d'images : cadence cible « {settings.target_fps} » invalide.")
                elif source_rate <= 0:
                    # Sans cadence source, le rapport retomberait à 1 (métadonnées
                    # dynamiques non étendues, contrôle du nombre de trames faussé).
                    errors.append(
                        f"Interpolation d'images : cadence de {source.name} inconnue ; "
                        "choisir un facteur (x2, x2,5, x3, x4) plutôt qu'une cadence cible."
                    )
                elif settings.ratio(info.decode_rate) <= video.filters.field_rate_multiplier():
                    errors.append(
                        f"Interpolation d'images : la cadence cible ({float(target):.3f} i/s) doit dépasser "
                        f"celle de {source.name}"
                        + (" après désentrelacement (une image par champ)." if video.filters.field_rate_multiplier() > 1 else ".")
                    )
            elif settings.factor not in _INTERPOLATION_FACTORS:
                errors.append(
                    f"Interpolation d'images : facteur x{settings.factor} non supporté "
                    f"(valeurs : {', '.join(f'x{f}' for f in _INTERPOLATION_FACTORS)})."
                )
            if settings.quality not in _INTERPOLATION_MODELS:
                errors.append(f"Interpolation d'images : qualité « {settings.quality} » inconnue.")
            if settings.mode not in _INTERPOLATION_MODES:
                errors.append(f"Interpolation d'images : mode « {settings.mode} » inconnu.")
            if int(settings.tta) not in _INTERPOLATION_TTA_LEVELS:
                errors.append(
                    f"Interpolation d'images : TTA x{settings.tta} non supporté "
                    f"(valeurs : {', '.join(f'x{n}' for n in _INTERPOLATION_TTA_LEVELS if n > 1)})."
                )
            rife_bin = self._rife_bin
            if not rife_bin or not (Path(rife_bin).is_file() or shutil.which(rife_bin)):
                errors.append(
                    "Interpolation d'images : moteur muxiveo-rife introuvable "
                    "(installer le moteur vidéo MVO depuis la page Extensions)."
                )
            else:
                resolved = str(shutil.which(rife_bin) or rife_bin)
                errors.extend(_rife_support_errors(
                    _rife_capabilities(resolved, self._probe_cancel_event),
                    _compatible_preset(settings.quality, resolved, self._probe_cancel_event),
                    tta=settings.tta_passes(), rife_bin=resolved,
                ))
            if self._video_stream_is_interlaced(source, self._video_stream_from_settings(video)) and not (
                video.filters.yadif_enabled
            ):
                errors.append(
                    f"Interpolation d'images : {source.name} est entrelacée ; "
                    "activez le désentrelacement (appliqué avant l'interpolation)."
                )
        return errors

    def _prepare_restore_statistics(self, video: VideoEncodeSettings, *, work_dir: Path, index: int) -> VideoEncodeSettings:
        """Restauration, Netteté d'une source PQ : statistiques de la source et de l'image traitée mesurées par le moteur
        pendant l'encodage (D-e), pour MaxCLL/MaxFALL (écrits après l'encodage, SEI CLL et élément Colour ; ceux de
        la source restent si l'écart est invisible, ``written_light_levels`` ; rien de provisoire n'est transmis à
        l'encodeur) et pour le contrôle des métadonnées Dolby Vision / HDR10+ copiées (``dynamic_metadata_adequacy``)."""
        measure = _restore_measures_light_levels(video)
        check = _restore_checks_dynamic_metadata(video)
        if not (measure or check):
            return video
        prefix = f"Piste vidéo #{index} — "
        resolved = str(shutil.which(self._rife_bin) or self._rife_bin) if self._rife_bin else ""
        if not resolved or not all(_rife_supports(resolved, option, self._probe_cancel_event)
                                   for option in ("frame-statistics", "source-statistics")):
            self.log_message.emit("WARN", prefix + "muxiveo-rife sans statistiques des trames : "
                                  + ("MaxCLL/MaxFALL de la source conservés, " if measure else "")
                                  + ("métadonnées dynamiques copiées sans contrôle, " if check else "")
                                  + "mettre à jour le moteur vidéo MVO.")
            return video
        video = dataclasses.replace(video, restore_statistics=work_dir / f"restore_statistics_{index}.jsonl",
                                    restore_source_statistics=work_dir / f"restore_source_statistics_{index}.jsonl")
        if not measure:
            return video
        self.log_message.emit("INFO", prefix + f"MaxCLL/MaxFALL mesurés sur {engine_image_label(video)} (statistiques du moteur).")
        from core.fel.preparation import measured_by_engine

        return measured_by_engine(video)

    def _restoration_validation_errors(self, config: EncodeConfig) -> list[str]:
        """Contrôles propres à la Restauration et à la Netteté (outil, capacités, cadence, entrelacement).

        Avec l'interpolation, outil, cadence et entrelacement sont déjà contrôlés par
        ``_interpolation_validation_errors`` (même pipe y4m) : seules les capacités du moteur s'ajoutent.
        """
        errors: list[str] = []
        for video in self._video_tracks(config):
            restores, sharpens = video.restoration.is_active(), video.sharpness.is_active()
            if not (restores or sharpens):
                continue
            label = ("Améliorer l'image" if video.enhance else "MVO-R2 et Netteté" if restores and sharpens
                     else "MVO-R2" if restores else "Netteté")
            if video.codec == "copy":
                errors.append(f"{label} : impossible avec le codec vidéo COPY (réencodage requis).")
                continue
            rife_bin = self._rife_bin
            available = bool(rife_bin) and (Path(str(rife_bin)).is_file() or bool(shutil.which(str(rife_bin))))
            if available:
                resolved = str(shutil.which(str(rife_bin)) or rife_bin)
                capabilities = _rife_capabilities(resolved, self._probe_cancel_event)
                if video.enhance:
                    errors.extend(_enhance_support_errors(capabilities))
                if restores and not video.enhance:
                    errors.extend(_restore_support_errors(capabilities, video.restoration))
                if sharpens and not video.enhance:
                    errors.extend(_sharpen_support_errors(capabilities))
            if video.interpolates():
                continue
            if not available:
                errors.append(
                    f"{label} : moteur muxiveo-rife introuvable "
                    "(installer le moteur vidéo MVO depuis la page Extensions)."
                )
            source = self._video_source_from_settings(config, video)
            # Le y4m ne porte pas d'horodatage : source VFR normalisée CFR, ce qui fausserait les métadonnées
            # dynamiques indexées par trame.
            if _outputs_dynamic_hdr(video) and self._interpolation_source(video, source).is_vfr:
                errors.append(
                    f"{label} : {source.name} est à cadence variable (VFR) ou a des images manquantes. La copie Dolby Vision / HDR10+ "
                    "impose de conserver chaque trame, ce qui fausserait la durée : désactiver la copie DoVi / "
                    "HDR10+ (la cadence sera alors normalisée) ou "
                    + ("« Améliorer l'image »." if video.enhance else "ces traitements." if restores and sharpens
                       else "le débruitage MVO-R2." if restores else "la Netteté.")
                )
            if self._video_stream_is_interlaced(source, self._video_stream_from_settings(video)) and not (
                video.filters.yadif_enabled
            ):
                errors.append(
                    f"{label} : {source.name} est entrelacée ; "
                    f"activez le désentrelacement (appliqué avant {label})."
                )
        return errors

    def _video_stream_is_interlaced(self, source: Path, stream_index: int) -> bool:
        payload = self._ffprobe_streams_payload(source) or {}
        for stream in self._ffprobe_stream_dicts(payload):
            if int(str(stream.get("index", -1))) == stream_index:
                return str(stream.get("field_order") or "").lower() in {"tt", "bb", "tb", "bt"}
        return False

    # ------------------------------------------------------------------
    # Backend de muxage final (lot 2)
    # ------------------------------------------------------------------

    def _needs_split_video_encode(self, config: EncodeConfig) -> bool:
        """Piste unique encodée par FFmpeg à part, sans injection de métadonnées dynamiques.

        Interpolation (la vidéo transite par un pipe y4m) ou SEI HDR10 statiques posés
        après encodage : la commande FFmpeg directe (toutes pistes en une passe) est
        remplacée par l'encode vidéo seul suivi de l'assemblage du pipeline multi-pistes.
        """
        from core.fel.preparation import requested
        primary = self._primary_video_settings(config)
        if requested(primary) and not _is_nvencc_codec_runtime(primary.codec):
            return True
        if self._is_multi_video(config) or self._needs_metadata_inject(config):
            return False
        video = self._primary_video_settings(config)
        if not (video.uses_engine() or _needs_static_hdr_sei_reinjection_domain(video)):
            return False
        return getattr(self._backend_for_config(config), "backend_id", "ffmpeg") == "ffmpeg"

    def _mux_pipeline_kind(self, config: EncodeConfig) -> str:
        """Pipeline d'assemblage final visé par cette configuration."""
        if self._is_multi_video(config) or self._needs_split_video_encode(config):
            return _PIPELINE_MULTI_VIDEO
        if self._needs_metadata_inject(config):
            return _PIPELINE_METADATA_INJECT
        backend = self._backend_for_config(config)
        if getattr(backend, "backend_id", "ffmpeg") != "ffmpeg":
            return _PIPELINE_NVENCC_DIRECT
        return _PIPELINE_FFMPEG_DIRECT

    def select_mux_backend(self, config: EncodeConfig) -> _EncodeMuxDecision:
        """Décision de backend de muxage final (orthogonale au backend vidéo), prise comme au lancement : vidéos Blu-ray
        reconstituées et flux bruts copiés vus dans le MKV préparé."""
        planned = self._with_planned_raw_copies(self._with_inspected_p7(config))
        return _select_encode_mux_backend(planned, pipeline=self._mux_pipeline_kind(config))

    def execution_preview(self, config: EncodeConfig) -> dict[str, object]:
        """Preview d'exécution : encodeur vidéo et muxeur Matroska séparés.

        Expose le backend d'encodage vidéo, le backend de muxage demandé et
        sélectionné, la raison du choix, les artefacts temporaires prévus,
        le pic d'espace du dossier de travail et les post-patchs prévus.
        """
        from core.workflows.encode.raw_copy import prepared_path

        decision = self.select_mux_backend(config)
        encoder_backend = getattr(self._backend_for_config(config), "backend_id", "ffmpeg")
        phases, _estimated = self._storage_phases(config)
        artifacts = [f"<work>/{prepared_path(source, rank, Path()).name}"
                     for rank, source in enumerate(self._raw_copies(config))]
        if decision.pipeline == _PIPELINE_NVENCC_DIRECT:
            artifacts.append("<work>/nvencc_intermediate.mkv")
        if decision.pipeline == _PIPELINE_MULTI_VIDEO or (
            decision.selected == "native" and decision.pipeline == _PIPELINE_FFMPEG_DIRECT
        ):
            for index, video in enumerate(self._video_tracks(config)):
                if str(video.codec or "").strip().lower() != "copy" or _generates_hdr10plus(video):
                    artifacts.append(f"<work>/video_{index}.mkv")
        if decision.pipeline == _PIPELINE_METADATA_INJECT:
            artifacts.extend(("<work>/enc_video.mkv", "<work>/miniature.mkv", "<work>/enc.hevc"))
            if decision.selected != "native":
                artifacts.append("<work>/enc_wrapped.mkv")
        for index, video in enumerate(self._video_tracks(config), start=1):
            if _generates_hdr10plus(video):
                artifacts.append(f"<work>/generated_hdr10plus_{index}.json")
        if decision.selected == "native":
            for index, audio in enumerate(config.audio_tracks):
                codec = str(audio.codec or "copy").strip().lower()
                if codec != "copy" or audio.extract_truehd_core:
                    artifacts.append(f"<work>/native_audio_{index}.mkv")
        return {
            "plan_version": 1,
            "video_encode_backend": encoder_backend,
            "requested_mux_backend": decision.requested,
            "selected_mux_backend": decision.selected,
            "selection_reason": decision.reason,
            "pipeline": decision.pipeline,
            "fallback": decision.uses_fallback,
            "native_diagnostics": list(decision.diagnostics),
            "temporary_artifacts": artifacts,
            "estimated_temp_disk_bytes": max(phase.work_bytes for phase in phases),
            "post_patches": (
                ["muxing_app", "language"] if decision.selected == "ffmpeg" else []
            ),
        }

    def parse_progress(
        self,
        config: EncodeConfig,
        line: str,
    ) -> _ProgressEvent | None:
        rife = _parse_rife_progress(line)
        if rife is not None:
            # Interpolation : RIFE est l'étage qui connaît la position dans la
            # source (l'encodeur lit un pipe sans durée ni nombre de trames).
            total = self._interpolation_total_source_frames(config)
            return _ProgressEvent(
                raw_line=line,
                percent=rife.percent(total),
                fps=rife.fps_out,
                eta_seconds=rife.eta_seconds(total),
                should_log=False,
            )
        return self._backend_for_config(config).parse_progress(line)

    def _interpolation_total_source_frames(self, config: EncodeConfig) -> int | None:
        """Trames source de la piste interpolée (durée × cadence ffprobe)."""
        video = self._primary_video_settings(config)
        source = self._video_source_from_settings(config, video)
        payload = self._ffprobe_streams_payload(source) or {}
        stream_index = self._video_stream_from_settings(video)
        stream = next(
            (s for s in self._ffprobe_stream_dicts(payload) if int(str(s.get("index", -1))) == stream_index),
            {},
        )
        fps = self._fps_expr_to_float(stream.get("avg_frame_rate") or stream.get("r_frame_rate"))
        duration = config.duration_s
        if not duration:
            fmt = payload.get("format")
            duration = self._fps_expr_to_float(fmt.get("duration")) if isinstance(fmt, dict) else None
        if not fps or not duration:
            return None
        return int(round(float(duration) * fps))

    # ------------------------------------------------------------------
    # Exécution
    # ------------------------------------------------------------------

    def _log_workflow_type(self, workflow_kind: str) -> None:
        self.log_message.emit("INFO", f"WORKFLOW TYPE - {workflow_kind}")
        # Build exacte de l'outil (diagnostic : FFmpeg master change chaque jour).
        self.log_message.emit("INFO", ffmpeg_version_log_line(self._ffmpeg))

    def _log_step(self, step_index: int, step_name: str) -> None:
        self.log_message.emit("INFO", f"STEP {step_index} - {step_name}")

    @staticmethod
    def _absolute_paths_config(config: EncodeConfig) -> EncodeConfig:
        """Config aux chemins résolus en absolu (même filet que le remux).

        FFmpeg s'exécute depuis le workspace (``work_dir``/dossier source)
        tandis que la transaction et les post-actions résolvent le candidat
        depuis le cwd du processus — un chemin relatif serait créé puis
        cherché à deux endroits différents.
        """
        from dataclasses import replace as _replace

        def _abs(path: Path | str) -> Path:
            return Path(path).expanduser().resolve()

        def _abs_settings(settings):
            if settings is None or not getattr(settings, "source_path", None):
                return settings
            return _replace(settings, source_path=_abs(settings.source_path))

        return _replace(
            config,
            source=_abs(config.source),
            output=_abs(config.output),
            work_dir=_abs(config.work_dir) if config.work_dir else None,
            video=_abs_settings(config.video),
            video_tracks=[_abs_settings(video) for video in config.video_tracks],
            audio_tracks=[_abs_settings(audio) for audio in config.audio_tracks],
            subtitle_tracks=[(_abs(path), int(index)) for path, index in config.subtitle_tracks],
            attachment_streams=[(_abs(path), int(index)) for path, index in config.attachment_streams],
            extra_attachments=[_abs(path) for path in config.extra_attachments],
            tag_sources=[_abs(path) for path in config.tag_sources],
            track_time_offsets=[
                _replace(offset, source_path=_abs(offset.source_path))
                for offset in config.track_time_offsets
            ],
        )

    def run(
        self,
        config: EncodeConfig,
        *,
        validate: bool = True,
        retain_failed_work_dir: bool = False,
        existing: ExistingPolicy | None = None,
    ) -> TaskSignals:
        """
        Lance l'encodage dans un thread secondaire.

        ``existing`` : sort d'une destination présente, décidé sous la réservation (défaut : remplacement
        admis) ; refus → :class:`~core.output_commit.OutputRefusedError` levée telle quelle.

        Le mode taille cible exécute deux passes séquentiellement
        dans le même thread et retourne un unique TaskSignals.

        ``retain_failed_work_dir`` (GUI) : en cas d'échec, un dossier de travail
        contenant déjà des fichiers produits (hors pièces jointes) n'est pas
        supprimé ; ``failed_work_dir_retained`` le remet à l'interface.
        """
        retain_kwargs: dict[str, Any] = {"retain_failed_work_dir": True} if retain_failed_work_dir else {}
        # Chemins absolus AVANT tout : plan, contrat, commande et transaction
        # doivent consommer exactement les mêmes chemins que l'exécution.
        config = self._absolute_paths_config(config)
        if self._generate_nfo:
            # NFO écrit après le job : jamais sur un fichier qu'il lit (pièce jointe externe, source).
            from core.sidecar_output import encode_input_paths, nfo_input_conflict

            conflict = nfo_input_conflict(config.output, encode_input_paths(config))
            if conflict:
                raise EncodeError(conflict)
        # Destination réservée pour toute la durée du job : un second job vers
        # la même sortie échoue ici, avant toute préparation.
        try:
            reservation = OutputReservation.acquire(config.output, existing=existing)
        except OutputBusyError as exc:
            raise EncodeError(str(exc)) from exc
        try:
            from core.bluray import disc_write_conflict
            from core.sidecar_output import encode_input_paths

            # Revérifiée sous la réservation (lien ou destination changés depuis la validation).
            conflict = disc_write_conflict(config.output, encode_input_paths(config))
            if conflict:
                raise EncodeError(conflict)
            leases = self._engine_leases(config)
        except BaseException:
            reservation.release()
            raise

        def release() -> None:
            reservation.release()
            for lease in leases:
                lease.release()

        try:
            if not validate:
                signals = self._run_async_preparation(config, **retain_kwargs)
            else:
                signals = self._run_with_preparation(config, validate=True, **retain_kwargs)
        except BaseException:
            release()
            raise
        signals.connect_terminal(
            finished=lambda *_args: release(),
            failed=lambda *_args: release(),
            cancelled=lambda *_args: release(),
            direct=True,
        )
        return signals

    def _engine_leases(self, config: EncodeConfig) -> list:
        """Baux des extensions utilisées par l'encodage (moteur muxiveo-rife, accélération TensorRT) : jamais
        retirées par un nettoyage ou une suppression pendant le job ; extension en cours de modification →
        :class:`EncodeError`."""
        tracks = [*(config.video_tracks or ()), *([config.video] if config.video is not None else [])]
        if not any(getattr(video, "uses_engine", lambda: False)() for video in tracks) or not self._rife_bin:
            return []
        from core import plugins

        engine = shutil.which(self._rife_bin) or self._rife_bin
        try:
            return plugins.leases_for(engine, self._rife_trt_plugin or None)
        except (OSError, plugins.PluginError) as exc:
            raise EncodeError(f"Moteur vidéo indisponible : {exc}") from exc

    def _run_async_preparation(self, config: EncodeConfig, *, retain_failed_work_dir: bool = False) -> TaskSignals:
        return self._preparation_runner().run_async_preparation(
            config, retain_failed_work_dir=retain_failed_work_dir,
        )

    @staticmethod
    def _check_cancelled(signals: TaskSignals | None) -> None:
        if signals is not None and signals._cancel_event.is_set():
            raise TaskCancelledError()

    def _run_with_preparation(
        self,
        config: EncodeConfig,
        *,
        validate: bool,
        prep_signals: TaskSignals | None = None,
        retain_failed_work_dir: bool = False,
    ) -> TaskSignals:
        # Ce prérequis reste obligatoire pour run(validate=False), avant
        # préparation et encodage des artefacts vidéo.
        errors = self._sync_rewrite_errors(config)
        if errors:
            raise EncodeError("\n".join(errors))
        if prep_signals is not None:
            from core.bluray import is_bluray_playlist
            from core.subprocess_utils import ProbeCancelledError

            sources = dict.fromkeys(self._video_source_from_settings(config, video)
                                    for video in self._video_tracks(config))
            for source in sources:
                if not is_bluray_playlist(source):
                    continue
                try:
                    payload = self._hdr_metadata_service.ffprobe_streams_payload(
                        source, cancel_event=prep_signals._cancel_event,
                    )
                except ProbeCancelledError as exc:
                    raise TaskCancelledError() from exc
                if payload is None:
                    raise EncodeError(f"Flux de la playlist Blu-ray illisibles : {source.name}")
        return self._preparation_runner().run_with_preparation(
            config,
            validate=validate,
            prep_signals=prep_signals,
            retain_failed_work_dir=retain_failed_work_dir,
        )

    def _sync_rewrite_errors(self, config: EncodeConfig) -> list[str]:
        try:
            required = subtitle_conversion_lookup(config).keys() | subtitle_edits_lookup(config).keys()
        except EncodeError as exc:
            return [str(exc)]
        if not self._sync_rewrite_enabled and any(key not in required
                                                  for key in _track_time_offset_calibration_lookup_plan(config)):
            return [
                "Synchronisation multi-segments : la réécriture sync réelle est requise "
                "(activer sync.rewrite_enabled)."
            ]
        return []

    def _preparation_runner(self) -> _EncodePreparationRunner:
        return _EncodePreparationRunner(
            _EncodePreparationRunnerCallbacks(
                run_with_preparation=self._run_with_preparation,
                validate_config=self.validate,
                check_cancelled=self._check_cancelled,
                log_workflow_type=self._log_workflow_type,
                log_step=self._log_step,
                log=self.log_message.emit,
                prepare_attachment_config=self._prepare_attachment_config,
                prepare_process_work_dir=prepare_process_work_dir,
                relocate_tmdb_covers_to_process_dir=relocate_tmdb_covers_to_process_dir,
                download_tmdb_cover=download_tmdb_cover,
                is_multi_video=self._is_multi_video,
                normalize_dynamic_hdr_multi=self._normalize_dynamic_hdr_multi,
                normalize_dynamic_hdr_config=self._normalize_dynamic_hdr_config,
                is_video_passthrough=self._is_video_passthrough,
                wants_dynamic_hdr_copy=self._wants_dynamic_hdr_copy,
                wants_dovi_profile_normalization=self._wants_dovi_profile_normalization,
                needs_metadata_inject=self._needs_metadata_inject,
                report_storage_forecast=self._report_storage_forecast,
                build_encode_plan=self._build_encode_plan,
                bind_output_hooks=self._bind_output_hooks,
                run_multi_video_pipeline=self._run_multi_video_pipeline,
                run_with_metadata_inject=self._run_with_metadata_inject,
                run_direct_output=self._run_direct_output,
                select_mux_backend=self.select_mux_backend,
                needs_split_video_encode=self._needs_split_video_encode,
                config_warnings=self.config_warnings,
                resolve_source_color_transfer=self.resolve_source_color_transfer,
                resolve_dovi_sources=self.resolve_dovi_sources,
                prepare_dovi_sources=self.prepare_dovi_sources,
                request_failed_work_dir_retention=self._failed_work_dir_retention.request,
                retain_failed_work_dir=self._retain_failed_work_dir,
            )
        )

    def _run_direct_output(
        self,
        config: EncodeConfig,
        cleanup_paths: list[Path],
        *,
        prep_signals: TaskSignals | None = None,
        plan: _EncodePlan | None = None,
        mux_decision: _EncodeMuxDecision | None = None,
    ) -> TaskSignals:
        native_mux = mux_decision is not None and mux_decision.selected == "native"
        backend = self._backend_for_config(config)
        if getattr(backend, "backend_id", "ffmpeg") != "ffmpeg":
            if native_mux:
                # Assemblage final natif : le runner NVEncC reçoit l'assembleur
                # directement, sans post-patch conteneur en aval.
                signals = self._run_nvencc_direct_output(
                    config,
                    cleanup_paths,
                    prep_signals=prep_signals,
                    plan=plan,
                    mux_decision=mux_decision,
                )
                return signals
            signals = backend.run(
                config,
                cleanup_paths,
                prep_signals=prep_signals,
                ctx=self._backend_context(plan=plan or self._build_encode_plan(config)),
            )
            return signals

        if native_mux:
            return self._run_ffmpeg_direct_native_output(
                config,
                cleanup_paths,
                prep_signals=prep_signals,
                plan=plan,
            )

        return self._run_ffmpeg_direct_output(
            config,
            cleanup_paths,
            prep_signals=prep_signals,
            plan=plan,
        )

    def _run_ffmpeg_direct_native_output(
        self,
        config: EncodeConfig,
        cleanup_paths: list[Path],
        *,
        prep_signals: TaskSignals | None = None,
        plan: _EncodePlan | None = None,
    ) -> TaskSignals:
        """Encode the video-only artifact, then let the native writer mux it.

        The historical direct FFmpeg path encoded and muxed in one command.
        Forced native mode instead writes a disposable mono-video MKV; audio,
        subtitles, tags and attachments are added only by
        ``assemble_encode_output_native``.
        """
        signals = prep_signals or TaskSignals()
        encode_plan = plan or self._build_encode_plan(config)
        work_dir = Path(config.work_dir or config.source.parent)
        video = self._primary_video_settings(config)
        source = self._video_source_path(config)
        video_offset_ms = _track_offset_ms_plan(
            dict(encode_plan.offset_lookup),
            track_type="video",
            source_path=source,
            stream_index=self._video_stream_index(config),
        )
        is_copy = str(video.codec or "copy").strip().lower() == "copy"
        is_source_mkv = source.suffix.lower() in MATROSKA_EXTENSIONS
        if is_copy and is_source_mkv:
            stream_idx = self._video_stream_index(config)
            actual_track_idx = stream_idx
            try:
                from core.matroska.reader import MatroskaReader
                r = MatroskaReader(source)
                tracks = r.tracks()
                if 0 <= stream_idx < len(tracks) and tracks[stream_idx].track_type == 1:
                    actual_track_idx = stream_idx
                else:
                    v_indices = [i for i, t in enumerate(tracks) if t.track_type == 1]
                    if v_indices:
                        actual_track_idx = v_indices[0]
            except (OSError, ValueError) as exc:
                self.log_message.emit("WARN", f"Impossible d'inspecter les pistes vidéo Matroska : {exc}")
                actual_track_idx = stream_idx
            video_artifacts = [_NativeVideoArtifactRef(source, track_index=actual_track_idx, offset_ms=video_offset_ms)]
            commands: list[list[str]] = []
            intermediate = None
        elif is_copy and is_streamable_source(source):
            # Copie depuis MP4/MOV : piste lue en flux par l'assemblage natif
            # (producteur FFmpeg sur pipe), aucun fichier vidéo intermédiaire.
            video_artifacts = [_NativeVideoArtifactRef(
                source, track_index=self._video_stream_index(config), offset_ms=video_offset_ms,
            )]
            commands = []
            intermediate = None
        else:
            intermediate = work_dir / f"{config.output.stem}.native-video.mkv"
            cleanup_paths.append(intermediate)
            commands = self._build_video_only_mkv_commands(
                config, video, source, intermediate, offset_ms=video_offset_ms,
            )
            video_artifacts = [_NativeVideoArtifactRef(intermediate, reencoded=True, timeline_source=source,
                                                       source_stream_index=self._video_stream_index(config))]

        def _task() -> None:
            try:
                self._check_cancelled(signals)
                if commands:
                    self._log_step(5, "Encodage de l'artefact vidéo Matroska natif")
                    signals.progress.emit("Encodage vidéo…")
                    for index, command in enumerate(commands, start=1):
                        self._runner._run_cmd(
                            command,
                            cwd=work_dir,
                            label=f"ffmpeg-native-video-pass{index}",
                            progress_cb=signals.progress.emit,
                            signals=signals,
                        )
                self._check_cancelled(signals)
                self._log_step(6, "Assemblage final Matroska natif")
                space = WriteSpace(cancelled=signals._cancel_event.is_set,
                                   warn=lambda message: self.log_message.emit("WARN", message))
                with space.writing(config.output, produced_bytes([intermediate])):
                    _assemble_encode_output_native(
                        config,
                        video_artifacts=video_artifacts,
                        validation_override=self._validation_override_for(config),
                        resolved_subtitles=self._plan_resolved_subtitles(encode_plan),
                        track_metadata=encode_plan.track_metadata,
                        work_dir=work_dir,
                        signals=signals,
                        run_cmd=lambda cmd, label: self._runner._run_cmd(
                            cmd, signals=signals, cwd=work_dir,
                            label=label, progress_cb=signals.progress.emit,
                        ),
                        log=self.log_message.emit,
                        ffmpeg_bin=self._ffmpeg,
                        ffprobe_bin=self._ffprobe_path(),
                        sync_rewrite=self._native_sync_rewrite(signals),
                        ocr_converter=self._native_ocr_converter(signals, config),
                    )
                signals.finished.emit(str(config.output))
            except TaskCancelledError:
                signals.cancelled.emit()
            except Exception as exc:
                exc = _disk_full_error(exc, work_dir, config.output.parent) or exc
                signals.failed.emit(str(exc), exc)
            finally:
                if intermediate is not None:
                    remove_path(intermediate)

        if prep_signals is not None:
            _task()
            return signals
        executor = ThreadPoolExecutor(max_workers=1)
        signals.watch_future(executor.submit(_task))
        executor.shutdown(wait=False)
        return signals

    def _run_ffmpeg_direct_output(
        self,
        config: EncodeConfig,
        cleanup_paths: list[Path],
        *,
        prep_signals: TaskSignals | None = None,
        plan: _EncodePlan | None = None,
    ) -> TaskSignals:

        cwd = config.work_dir or config.source.parent
        plan = plan or self._build_encode_plan(config)
        signals = _DirectOutputRunner(
            _DirectOutputRunnerCallbacks(
                check_cancelled=self._check_cancelled,
                log_step=self._log_step,
                log_info=lambda message: self.log_message.emit("INFO", message),
                uses_two_pass=self._uses_two_pass,
                build_encode_plan=self._build_encode_plan,
                build_runtime_two_pass_with_sync=self._build_runtime_two_pass_with_sync,
                build_runtime_single_pass_with_sync=self._build_runtime_single_pass_with_sync,
                run_two_pass=self._run_two_pass,
                run_cmd=lambda cmd, cwd, label, progress_cb, signals: self._runner._run_cmd(
                    cmd,
                    signals=signals,
                    cwd=cwd,
                    label=label,
                    progress_cb=progress_cb,
                ),
                run_tool=lambda cmd, cwd, label: self._runner.run(cmd, cwd=cwd, label=label),
                finalize_ffmpeg=self._finalize_ffmpeg_output,
                cleanup_two_pass_logs=self._cleanup_two_pass_logs,
                before_async_start=lambda task_signals: self._bind_temp_cleanup(
                    task_signals, cleanup_paths,
                ),
            )
        ).run(
            config=config,
            cleanup_paths=cleanup_paths,
            cwd=cwd,
            prep_signals=prep_signals,
            plan=plan,
        )
        return signals

    def _run_direct_output_multisource_async(
        self,
        *,
        config: EncodeConfig,
        cleanup_paths: list[Path],
        cwd: Path,
        prep_signals: TaskSignals | None = None,
        plan: _EncodePlan | None = None,
    ) -> TaskSignals:
        return _DirectOutputRunner(
            _DirectOutputRunnerCallbacks(
                check_cancelled=self._check_cancelled,
                log_step=self._log_step,
                log_info=lambda message: self.log_message.emit("INFO", message),
                uses_two_pass=self._uses_two_pass,
                build_encode_plan=self._build_encode_plan,
                build_runtime_two_pass_with_sync=self._build_runtime_two_pass_with_sync,
                build_runtime_single_pass_with_sync=self._build_runtime_single_pass_with_sync,
                run_two_pass=self._run_two_pass,
                run_cmd=lambda cmd, cwd, label, progress_cb, signals: self._runner._run_cmd(
                    cmd,
                    signals=signals,
                    cwd=cwd,
                    label=label,
                    progress_cb=progress_cb,
                ),
                run_tool=lambda cmd, cwd, label: self._runner.run(cmd, cwd=cwd, label=label),
                finalize_ffmpeg=self._finalize_ffmpeg_output,
                cleanup_two_pass_logs=self._cleanup_two_pass_logs,
                before_async_start=lambda task_signals: self._bind_temp_cleanup(
                    task_signals, cleanup_paths,
                ),
            )
        ).run_multisource_async(
            config=config,
            cleanup_paths=cleanup_paths,
            cwd=cwd,
            prep_signals=prep_signals,
            plan=plan,
        )

    def _run_multi_video_pipeline(
        self,
        config: EncodeConfig,
        cleanup_paths: list[Path],
        *,
        prep_signals: TaskSignals | None = None,
        plan: _EncodePlan | None = None,
        mux_decision: _EncodeMuxDecision | None = None,
    ) -> TaskSignals:
        native_mux = mux_decision is not None and mux_decision.selected == "native"
        return _MultiVideoPipelineRunner(
            _MultiVideoPipelineRunnerCallbacks(
                ffmpeg_bin=self._ffmpeg,
                bins=dict(self._bins),
                max_parallel_video_encodes=_normalize_max_parallel_video_encodes(self._max_parallel_video_encodes),
                check_cancelled=self._check_cancelled,
                build_encode_plan=self._build_encode_plan,
                video_tracks=self._video_tracks,
                video_source_from_settings=self._video_source_from_settings,
                video_stream_from_settings=self._video_stream_from_settings,
                track_offset_ms=lambda lookup, **kwargs: _track_offset_ms_plan(lookup, **kwargs),
                offset_input_args=self._offset_input_args,
                parallel_video_worker_thread_count=self._parallel_video_worker_thread_count,
                copied_video_tag_args=self._copied_video_tag_args,
                video_encode_resource_key=self._video_encode_resource_key,
                parallel_video_min_available_ram_bytes=self._parallel_video_min_available_ram_bytes,
                video_prep_estimated_ram_bytes=self._video_prep_estimated_ram_bytes,
                format_bytes=_format_bytes_runtime,
                available_ram_bytes=EncodeWorkflow._available_ram_bytes,
                source_input_index_map=lambda sources, start_index: _source_input_index_map_plan(
                    sources,
                    start_index=start_index,
                ),
                strict_interleave=self._strict_interleave,
                prepare_container_metadata_inputs=self._prepare_container_metadata_inputs,
                ffmpeg_thread_args=self._ffmpeg_thread_args,
                append_offset_aux_inputs=self._append_offset_aux_inputs,
                build_offset_specs=lambda config, **kwargs: _build_offset_specs_plan(config, **kwargs),
                resolve_track_assembly_and_offset_remap=self._resolve_track_assembly_and_offset_remap,
                append_stream_maps_and_attachments=self._append_stream_maps_and_attachments,
                append_strict_interleave_mux_flags=self._append_strict_interleave_mux_flags,
                append_container_metadata_args=self._append_container_metadata_args,
                ffmpeg_progress_args=self._ffmpeg_progress_args,
                run_cmd=lambda cmd, cwd, label, progress_cb, signals: self._runner._run_cmd(
                    cmd,
                    cwd=cwd,
                    label=label,
                    progress_cb=progress_cb,
                    signals=signals,
                ),
                finalize_ffmpeg=self._finalize_ffmpeg_output,
                log_step=self._log_step,
                log_info=lambda message: self.log_message.emit("INFO", message),
                log_warn=lambda message: self.log_message.emit("WARN", message),
                ui_encode_progress_message=_ui_encode_progress_message,
                cleanup_two_pass_logs_for_prefix=self._cleanup_two_pass_logs_for_prefix,
                build_video_only_mkv_commands=self._build_video_only_mkv_commands,
                build_dovi_record_from_rpu=_build_dovi_record_from_rpu_runtime,
                build_multi_video_track_encode_commands=self._build_multi_video_track_encode_commands,
                two_pass_log_prefix=self._two_pass_log_prefix,
                native_assemble=self._native_assemble_multi if native_mux else None,
                validation_override=self._validation_override_for(config),
                regenerate_hdr10plus=self._regenerate_hdr10plus,
                stream_start_time=lambda path, stream: _stream_start_time(self._ffprobe_path(), Path(path), stream),
            )
        ).run(
            config,
            cleanup_paths,
            prep_signals=prep_signals,
            plan=plan,
        )

    def _retain_failed_work_dir(self, cleanup_paths: list[Path]) -> bool:
        """Échec : dossier de travail demandé gardé s'il contient déjà des fichiers produits.

        Les pièces jointes préparées ne comptent pas. Les chemins temporaires hors
        de ce dossier sont supprimés comme d'habitude. False : nettoyage normal.
        """
        for path in cleanup_paths:
            owned = self._failed_work_dir_retention.claim(path)
            if owned is None:
                continue
            payload = process_dir_payload_bytes(owned.path, excluded=_is_prepared_attachment_entry)
            if payload <= 0:
                return False
            for other in cleanup_paths:
                if other != owned.path and not other.is_relative_to(owned.path):
                    try:
                        remove_path(other)
                    except OSError:
                        pass
            self.failed_work_dir_retained.emit(RetainedProcessWorkDir(owned, payload))
            return True
        return False

    def _bind_temp_cleanup(self, signals: TaskSignals, cleanup_paths: list[Path]) -> None:
        """Supprime les fichiers/dossiers temporaires quand le workflow se termine."""
        self._signal_binding_service.bind_temp_cleanup(signals, cleanup_paths)

    def _bind_nfo_write(self, signals: TaskSignals, output: Path) -> None:
        if not self._generate_nfo:
            return
        self._signal_binding_service.bind_nfo_write(signals, output)

    def _write_nfo_after_commit(self, output: Path) -> None:
        if not self._generate_nfo:
            return
        write_mediainfo_nfo(
            output,
            log_cb=self.log_message.emit,
            mediainfo_bin=self._bins.get("mediainfo") or "mediainfo",
        )

    def _finalize_ffmpeg_output(
        self,
        config: EncodeConfig,
        command: list[str],
        cwd: Path | None,
        label: str,
        signals: TaskSignals,
        *,
        plan: _EncodePlan,
        extra_post_actions: tuple[PostAction, ...] = (),
        require_dovi_video_indexes: set[int] | None = None,
    ) -> str:
        """Exécute le muxage final FFmpeg dans une transaction atomique."""
        if require_dovi_video_indexes is None:
            require_dovi_video_indexes = _dovi_record_video_indexes(config)
        contract = build_encode_output_contract(
            config,
            plan,
            require_dovi_video_indexes=require_dovi_video_indexes,
            attachment_stream_expectations=self._attachment_stream_expectations(config),
            source_has_chapters=self._source_has_chapters_hint(config),
        )
        derived_statistics = self._derive_passthrough_statistics(config, plan)
        if config.output.suffix.lower() == ".mkv":
            extra_post_actions = (*extra_post_actions, *(
                functools.partial(MatroskaDoviBlockAdditionEditor().patch, record=video.copied_dovi_record,
                                  video_position=position)
                for position, video in enumerate(self._video_tracks(config)) if video.copied_dovi_record is not None))
        transaction = MatroskaOutputTransaction(
            output=config.output,
            contract=contract,
            ffprobe_bin=self._ffprobe_path(),
            run_command=self._run_transaction_command,
            post_actions=(
                self._muxing_post_action.apply_if_mkv,
                self._language_post_action.apply_if_mkv,
                lambda path: self._statistics_post_action.apply_if_mkv(
                    path, statistics_by_position=derived_statistics,
                ),
            ),
            write_nfo=self._write_nfo_after_commit if (self._generate_nfo and config.write_nfo) else None,
            warn=lambda message: self.log_message.emit("WARN", message),
            track_enabled_post_action=self._track_enabled_post_action,
            validation_override=self._validation_override_for(config),
            # Muxage final FFmpeg d'un job demandé en Auto = repli (le natif est retenu
            # pour toute sortie .mkv non bloquée) : filet de réassemblage natif.
            repair_interleave=(
                _normalize_mux_backend(getattr(config, "mux_backend", None)) == "auto"
                and config.output.suffix.lower() == ".mkv"
            ),
            info=lambda message: self.log_message.emit("INFO", message),
        )
        return transaction.execute(
            command,
            cwd=cwd,
            label=label,
            signals=signals,
            extra_post_actions=extra_post_actions,
        )

    @staticmethod
    def _derive_passthrough_statistics(
        config: EncodeConfig, plan: _EncodePlan,
    ) -> dict[int, tuple[int, int, int]] | None:
        """Dérive les statistiques de pistes si tout est en copie stricte sans transcodage."""
        video_tracks = getattr(config, "video_tracks", []) or []
        if not video_tracks and getattr(config, "video", None) is not None:
            video_tracks = [config.video]
        if not video_tracks:
            return None
        for v in video_tracks:
            if str(getattr(v, "codec", "") or "").strip().lower() != "copy":
                return None
            if bool(getattr(v, "tonemap_to_sdr", False)):
                return None

        for a in getattr(config, "audio_tracks", []) or []:
            if str(getattr(a, "codec", "") or "").strip().lower() != "copy":
                return None

        for offset in getattr(config, "track_time_offsets", []) or []:
            if int(getattr(offset, "offset_ms", 0) or 0) != 0 or getattr(offset, "calibration", None):
                return None

        if not plan.track_metadata:
            return None
        refs = [(Path(m.source), int(m.stream_index)) for m in plan.track_metadata]
        return derive_output_statistics(refs)

    def _run_transaction_command(
        self,
        command: list[str],
        cwd: Path | None,
        label: str,
        progress_cb: Callable[[str], None],
        signals: TaskSignals,
    ) -> str:
        """Conserve le libellé de commande, avec compatibilité des anciens doubles de test."""
        try:
            return self._runner._run_cmd(
                command,
                cwd=cwd,
                label=label,
                progress_cb=progress_cb,
                signals=signals,
            )
        except TypeError as exc:
            message = str(exc)
            if "label" not in message or "unexpected keyword" not in message:
                raise
            return self._runner._run_cmd(
                command,
                cwd=cwd,
                progress_cb=progress_cb,
                signals=signals,
            )

    def _bind_output_hooks(
        self,
        signals: TaskSignals,
        *,
        output: Path,
        cleanup_paths: list[Path] | None = None,
        include_temp_cleanup: bool = True,
        include_nfo: bool = True,
    ) -> None:
        if include_temp_cleanup and cleanup_paths is not None:
            self._bind_temp_cleanup(signals, cleanup_paths)
        if include_nfo and self._generate_nfo:
            self._bind_nfo_write(signals, output)

    def _storage_phases(self, config: EncodeConfig) -> tuple[tuple[StoragePhase, ...], bool]:
        """Étapes du job et leurs octets, d'après la configuration (voir :mod:`planning.storage_plan`)."""
        decision = self.select_mux_backend(config)
        return _plan_storage(
            config,
            probes=self._size_budget_probes(),
            pipeline=decision.pipeline,
            native=decision.selected == "native",
            needs_static_hdr_injection=_needs_static_hdr_sei_reinjection_domain,
            parallel=_normalize_max_parallel_video_encodes(self._max_parallel_video_encodes),
            raw_copies=self._raw_copies(config),
        )

    def _report_storage_forecast(self, config: EncodeConfig, *, signals: TaskSignals | None = None) -> None:
        """Besoin d'espace de chaque volume au journal ; n'arrête jamais le job."""
        if config.duration_s is None or config.duration_s <= 0:
            config = dataclasses.replace(config, duration_s=self._duration_probe(signals)(config.source))
        from core.i18n import translate_text

        try:
            phases, estimated = self._storage_phases(config)
            _storage_forecast_runtime(
                phases, estimated=estimated, work_dir=Path(config.work_dir or tempfile.gettempdir()),
                output_dir=config.output.parent,
            ).report(self.log_message.emit)
        except (OSError, ValueError, EncodeError) as exc:
            self.log_message.emit("WARN", translate_text("Espace disque nécessaire non estimé : {detail}", detail=exc))

    def _prepare_attachment_config(
        self,
        config: EncodeConfig,
        *,
        work_dir: Path,
        signals: TaskSignals | None = None,
    ) -> tuple[EncodeConfig, Path | None]:
        return _AttachmentPreparationService(
            _AttachmentPreparationServiceCallbacks(
                check_cancelled=self._check_cancelled,
                describe_attachment_stream=self._describe_attachment_stream,
                attachment_filename=_default_attachment_filename,
                unique_attachment_path=_unique_attachment_path_runtime,
                extract_attached_pic=lambda source, stream_idx, dest, task_signals: self._extract_attached_pic(
                    source,
                    stream_idx,
                    dest,
                    signals=task_signals,
                ),
                extract_attachment_data=lambda source, stream_idx, dest, task_signals: self._extract_attachment_data(
                    source,
                    stream_idx,
                    dest,
                    signals=task_signals,
                ),
            )
        ).prepare(
            config,
            work_dir=work_dir,
            signals=signals,
        )

    def _describe_attachment_stream(self, source: Path, stream_idx: int) -> dict[str, object]:
        return _probe_attachment_stream_runtime(
            source,
            stream_idx,
            ffprobe_bin=self._ffprobe_path(),
            subprocess_run=subprocess.run,
            text_kwargs_factory=subprocess_text_kwargs,
        )

    def _source_has_chapters_hint(self, config: EncodeConfig) -> bool | None:
        """Présence de chapitres dans une source non-Matroska (ffprobe).

        ``None`` pour une source Matroska (la sonde native du contrat fait
        foi) ou quand aucune copie de chapitres n'est demandée. Sans cet
        indice, une perte de chapitres MP4/MOV passerait la validation.
        """
        if not config.keep_chapters or config.chapter_overrides is not None:
            return None
        source = Path(config.source)
        try:
            with source.open("rb") as handle:
                if handle.read(4) == b"\x1a\x45\xdf\xa3":
                    return None
        except OSError:
            return None
        try:
            result = subprocess.run(
                [
                    self._ffprobe_path(), "-v", "error",
                    "-show_chapters", "-of", "json", str(source),
                ],
                capture_output=True,
                check=False,
                **subprocess_text_kwargs(),
            )
        except OSError:
            return None
        if result.returncode != 0:
            return None
        try:
            payload = json.loads(result.stdout or "{}")
        except ValueError:
            return None
        return bool(payload.get("chapters"))

    def _attachment_stream_expectations(
        self, config: EncodeConfig,
    ) -> tuple[ExpectedMatroskaAttachment, ...]:
        """Attentes des attachments embarqués copiés via ``attachment_streams``.

        Les noms sont calculés avec exactement le même descripteur et le même
        renommage que la commande de muxage (``filename=`` explicite) : le
        contrat de validation et la sortie FFmpeg restent alignés.
        """
        expectations: list[ExpectedMatroskaAttachment] = []
        for src_path, stream_idx in config.attachment_streams:
            meta = self._describe_attachment_stream(Path(src_path), int(stream_idx))
            mimetype = str(meta.get("mimetype") or "").strip() or "application/octet-stream"
            expectations.append(ExpectedMatroskaAttachment(
                name=_default_attachment_filename(meta, int(stream_idx)),
                media_type=mimetype,
            ))
        return tuple(expectations)

    def _extract_attached_pic(
        self,
        source: Path,
        stream_idx: int,
        dest: Path,
        *,
        signals: TaskSignals | None = None,
    ) -> None:
        _extract_attached_pic_runtime(
            source,
            stream_idx,
            dest,
            ffmpeg_bin=self._ffmpeg,
            ffmpeg_thread_args=self._ffmpeg_thread_args,
            check_cancelled=self._check_cancelled,
            log_info=lambda message: self.log_message.emit("INFO", message),
            run_cmd=lambda cmd, label, task_signals: self._runner._run_cmd(
                cmd,
                label=label,
                signals=task_signals,
            ),
            signals=signals,
        )

    def _extract_attachment_data(
        self,
        source: Path,
        stream_idx: int,
        dest: Path,
        *,
        signals: TaskSignals | None = None,
    ) -> None:
        _extract_attachment_data_runtime(
            source,
            stream_idx,
            dest,
            ffmpeg_bin=self._ffmpeg,
            ffmpeg_thread_args=self._ffmpeg_thread_args,
            check_cancelled=self._check_cancelled,
            log_info=lambda message: self.log_message.emit("INFO", message),
            run_cmd=lambda cmd, label, task_signals: self._runner._run_cmd(
                cmd,
                label=label,
                signals=task_signals,
            ),
            signals=signals,
        )

    def _run_two_pass(
        self,
        cmds: list[list[str]],
        cwd: Path | None,
        signals: TaskSignals | None = None,
    ) -> TaskSignals:
        return _TwoPassRunner(
            _TwoPassRunnerCallbacks(
                log_info=lambda message: self.log_message.emit("INFO", message),
                run_cmd=self._runner._run_cmd,
                cleanup_two_pass_logs=self._cleanup_two_pass_logs,
            )
        ).run(cmds, cwd, signals)

    @staticmethod
    def _cleanup_two_pass_logs(cwd: Path | None) -> None:
        _TwoPassLogCleanupService.cleanup(cwd)

    @staticmethod
    def _cleanup_two_pass_logs_for_prefix(prefix: Path) -> None:
        _TwoPassLogCleanupService.cleanup_for_prefix(prefix)

    @staticmethod
    def _normalize_frame_rate_expr(value: object) -> str | None:
        return _normalize_frame_rate_expr_runtime(value)

    def _mediainfo_video_fps_expr(self, source: Path) -> str | None:
        return _mediainfo_video_fps_expr_runtime(
            source,
            load_mediainfo_video_track=self._load_mediainfo_video_track,
        )

    def _mediainfo_video_is_vfr(self, source: Path) -> bool | None:
        return _mediainfo_video_is_vfr_runtime(
            source,
            load_mediainfo_video_track=self._load_mediainfo_video_track,
        )

    def _source_video_fps_expr(self, source: Path, *, stream_index: int | None = None) -> str:
        return _source_video_fps_expr_runtime(
            source,
            stream_index=stream_index,
            ffprobe_streams_payload=self._ffprobe_streams_payload,
            ffprobe_stream_dicts=self._ffprobe_stream_dicts,
            mediainfo_fps_expr=self._mediainfo_video_fps_expr,
        )

    @staticmethod
    def _nvencc_raw_input_needs_fps_hint(path: Path | str | None) -> bool:
        return _nvencc_raw_input_needs_fps_hint_runtime(path)

    def _nvencc_input_fps_hint(
        self,
        *,
        source_for_fps: Path,
        input_path: Path | str | None,
    ) -> str | None:
        if not self._nvencc_raw_input_needs_fps_hint(input_path):
            return None
        fps_expr = self._source_video_fps_expr(source_for_fps)
        return fps_expr or None

    def _nvencc_input_avsync_mode(
        self,
        *,
        source_for_timing: Path,
        input_path: Path | str | None,
    ) -> str | None:
        if input_path is None or self._nvencc_raw_input_needs_fps_hint(input_path):
            return None
        if self._source_is_vfr(source_for_timing):
            return "vfr"
        return None

    @staticmethod
    def _nvencc_can_use_native_timestamps(path: Path | str | None) -> bool:
        return _nvencc_can_use_native_timestamps_runtime(path)

    @staticmethod
    def _nvencc_crop_offsets_from_extra_params(extra_params: str) -> tuple[int, int, int, int] | None:
        return _nvencc_crop_offsets_from_extra_params_runtime(extra_params)

    def _nvencc_dovi_rpu_prm(self, video: VideoEncodeSettings) -> str | None:
        return _nvencc_dovi_rpu_prm_runtime(video)

    def _resolve_nvencc_input_routing(self, config: EncodeConfig) -> _NvenccInputRouting:
        routing = _NvenccInputRouter(
            self._nvencc_routing_callbacks(stream_index=self._video_stream_index(config))
        ).resolve(config)
        if routing.video.quality_mode == QualityMode.SIZE:
            # Taille cible : VBR plafonné au débit calculé (une passe).
            sized = dataclasses.replace(routing.video, bitrate_kbps=self._size_to_bitrate_kbps(config))
            routing = dataclasses.replace(routing, video=sized)
        return routing

    def _nvencc_routing_callbacks(self, *, stream_index: int = 0) -> _NvenccRoutingCallbacks:
        return _NvenccRoutingCallbacks(
            primary_video_settings=self._primary_video_settings,
            video_source_path=self._video_source_path,
            video_stream_index=self._video_stream_index,
            video_codec_of=self._video_codec_of,
            source_video_fps_expr=(self._source_video_fps_expr if stream_index == 0 else
                lambda source: self._source_video_fps_expr(source, stream_index=stream_index)),
            source_is_vfr=(self._source_is_vfr if stream_index == 0 else
                lambda source: self._source_is_vfr(source, stream_index=stream_index)),
            nvencc_input_fps_hint=lambda source_for_fps, input_path: self._nvencc_input_fps_hint(
                source_for_fps=source_for_fps,
                input_path=input_path,
            ),
            nvencc_input_avsync_mode=lambda source_for_timing, input_path: self._nvencc_input_avsync_mode(
                source_for_timing=source_for_timing,
                input_path=input_path,
            ),
            nvencc_dovi_rpu_prm=self._nvencc_dovi_rpu_prm,
            source_video_dimensions=(self._source_video_dimensions if stream_index == 0 else
                lambda source: self._source_video_dimensions(source, stream_index=stream_index)),
            probe_dovi_l5_offsets=(self._probe_dovi_l5_offsets if stream_index == 0 else
                lambda source: self._probe_dovi_l5_offsets(source, stream_index=stream_index)),
            p5_native_ready=self._nvencc_p5_native_ready,
            libplacebo_ready=self._nvencc_libplacebo_ready,
        )

    def set_probe_cancel_event(self, cancel_event: threading.Event | None) -> None:
        """Jeton des sondes internes (bandes L5 du RPU) d'une opération headless ; ``None`` : sans annulation."""
        self._probe_cancel_event = cancel_event

    def _probe_dovi_l5_offsets(self, source: Path, *, stream_index: int = 0,
                               cancel_event: threading.Event | None = None) -> tuple[int, int, int, int] | None:
        """Bandes L5 du RPU (sonde facultative : ``None`` si indisponible ; l'annulation remonte)."""
        from core.dovi_profile_detector import DoviProfileDetector
        from core.subprocess_utils import ProbeCancelledError

        dovi_bin = self._bins.get("dovi_tool") or "dovi_tool"
        try:
            key = (dovi_bin, self._ffmpeg, self._ffprobe_path())
            if getattr(self, "_dovi_geometry_detector_key", None) != key:
                self._dovi_geometry_detector = DoviProfileDetector(
                    dovi_tool_bin=dovi_bin, ffmpeg_bin=self._ffmpeg,
                    ffprobe_bin=self._ffprobe_path(),
                )
                self._dovi_geometry_detector_key = key
            return self._dovi_geometry_detector.probe_l5_offsets(
                source, stream_index=stream_index,
                cancel_event=cancel_event if cancel_event is not None else self._probe_cancel_event)
        except ProbeCancelledError:
            raise
        except Exception:
            return None

    def _source_video_dimensions(self, source: Path, *, stream_index: int | None = None) -> tuple[int, int]:
        return _source_video_dimensions_runtime(
            source,
            stream_index=stream_index,
            ffprobe_streams_payload=self._ffprobe_streams_payload,
            ffprobe_stream_dicts=self._ffprobe_stream_dicts,
        )

    def _source_is_vfr(self, source: Path, *, tolerance: float = 0.01, stream_index: int | None = None) -> bool:
        return _source_is_vfr_runtime(
            source,
            ffprobe_streams_payload=self._ffprobe_streams_payload,
            ffprobe_stream_dicts=self._ffprobe_stream_dicts,
            mediainfo_is_vfr=self._mediainfo_video_is_vfr,
            tolerance=tolerance,
            stream_index=stream_index,
        )

    @staticmethod
    def _fps_expr_to_float(value: object) -> float | None:
        return _fps_expr_to_float_runtime(value)

    def _resolve_global_tags(self, config: EncodeConfig) -> dict[str, str]:
        tags = _common_resolve_global_tags(config.tag_overrides, "")
        tags["title"] = config.file_title
        return tags

    def _build_multi_video_final_mux_command(
        self,
        config: EncodeConfig,
        prepared_video_inputs: list[dict[str, object]],
        *,
        chapter_materialize_dir: Path | None = None,
        plan: _EncodePlan | None = None,
    ) -> list[str]:
        return _EncodeFinalMuxBuilder(
            _EncodeFinalMuxBuilderCallbacks(
                ffmpeg_bin=self._ffmpeg,
                ffmpeg_progress_args=self._ffmpeg_progress_args,
                ffmpeg_thread_args=self._ffmpeg_thread_args,
                video_tracks=self._video_tracks,
                video_source_from_settings=self._video_source_from_settings,
                video_stream_from_settings=self._video_stream_from_settings,
                build_encode_plan=self._build_encode_plan,
                prepare_container_metadata_inputs=self._prepare_container_metadata_inputs,
                append_stream_maps_and_attachments=self._append_stream_maps_and_attachments,
                append_container_metadata_args=self._append_container_metadata_args,
                copied_video_tag_args=self._copied_video_tag_args,
            )
        ).build(
            config,
            prepared_video_inputs,
            chapter_materialize_dir=chapter_materialize_dir,
            plan=plan,
        )

    @staticmethod
    def _track_spec_for_track_order(track_order: int, video_count: int, audio_count: int) -> tuple[str, int] | None:
        return _track_spec_for_track_order_runtime(track_order, video_count, audio_count)

    @staticmethod
    def _normalized_track_language_value(language: str, title: str | None = None) -> str | None:
        return _normalized_track_language_value_runtime(language, title)

    @staticmethod
    def _disposition_value_from_edit(edit) -> str | None:
        return _disposition_value_from_edit_runtime(edit)

    def _build_track_meta_args(
        self,
        config: EncodeConfig,
        plan: _EncodePlan | None = None,
    ) -> list[str]:
        return _TrackMetadataArgsBuilder(
            _TrackMetadataArgsBuilderCallbacks(
                video_tracks=self._video_tracks,
                log_warn=lambda message: self.log_message.emit("WARN", message),
            )
        ).build(config, plan=plan or self._build_encode_plan(config))

    def _run_with_metadata_inject(
        self,
        config: EncodeConfig,
        *,
        prep_signals: TaskSignals | None = None,
        plan: _EncodePlan | None = None,
        mux_decision: _EncodeMuxDecision | None = None,
    ) -> TaskSignals:
        native_mux = mux_decision is not None and mux_decision.selected == "native"
        return _MetadataInjectRunner(
            _MetadataInjectRunnerCallbacks(
                ffmpeg_bin=self._ffmpeg,
                bins=dict(self._bins),
                log_step=self._log_step,
                log_info=lambda message: self.log_message.emit("INFO", message),
                log_warn=lambda message: self.log_message.emit("WARN", message),
                check_cancelled=self._check_cancelled,
                video_source_path=self._video_source_path,
                video_stream_index=self._video_stream_index,
                dovi_sub_profile=lambda source, stream: self._dovi_sub_profile(source, stream, allow_tool_fallback=True),
                build_video_track_encode_commands=self._build_video_only_mkv_commands,
                two_pass_log_prefix=self._two_pass_log_prefix,
                cleanup_two_pass_logs_for_prefix=self._cleanup_two_pass_logs_for_prefix,
                build_encode_plan=self._build_encode_plan,
                source_input_index_map=lambda sources: _source_input_index_map_plan(sources, start_index=1),
                strict_interleave=self._strict_interleave,
                prepare_container_metadata_inputs=self._prepare_container_metadata_inputs,
                ffmpeg_thread_args=self._ffmpeg_thread_args,
                ffmpeg_progress_args=self._ffmpeg_progress_args,
                video_map_key=self._video_map_key,
                append_offset_aux_inputs=self._append_offset_aux_inputs,
                build_offset_specs=lambda config, **kwargs: _build_offset_specs_plan(config, **kwargs),
                resolve_track_assembly_and_offset_remap=self._resolve_track_assembly_and_offset_remap,
                video_map_arg=_video_map_arg_plan,
                append_stream_maps_and_attachments=self._append_stream_maps_and_attachments,
                append_strict_interleave_mux_flags=self._append_strict_interleave_mux_flags,
                append_container_metadata_args=self._append_container_metadata_args,
                run_cmd=lambda cmd, signals, cwd, progress_cb: self._runner._run_cmd(
                    cmd,
                    signals=signals,
                    cwd=cwd,
                    progress_cb=progress_cb,
                ),
                finalize_ffmpeg=self._finalize_ffmpeg_output,
                estimate_static_hdr=self._static_hdr_estimator.estimate_converted_static_hdr,
                report_static_hdr_estimate=self.static_hdr_estimate_ready.emit,
                report_static_hdr_failure=self.static_hdr_estimate_failed.emit,
                native_assemble=self._native_assemble_nvencc if native_mux else None,
                validation_override=self._validation_override_for(config),
            )
        ).run(
            config,
            prep_signals=prep_signals,
            plan=plan,
        )
