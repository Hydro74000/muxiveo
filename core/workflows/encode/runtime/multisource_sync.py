"""Encodage multi-source : décision d'entrelacement strict et entrées décalées.

Les pistes d'une autre source que la vidéo sont lues directement dans leur source ; l'entrelacement strict
(``-max_interleave_delta``) borne l'écart entre entrées quand des sous-titres en font partie.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from core.bluray import append_ffmpeg_input_args
from core.workflows.common.timeline_sync import (
    append_strict_interleave_mux_flags as _common_append_strict_interleave_mux_flags,
)
from core.workflows.encode.planning.offsets import offset_seconds as _offset_seconds_plan
from core.workflows.encode.planning.plan_models import EncodePlan
from core.workflows.encode.models import EncodeConfig
from core.workflows.encode.runtime_helpers import EncodeOffsetInputSpec


@dataclass(frozen=True)
class EncodeMultisourceSyncCallbacks:
    log: Callable[[str, str], None]
    build_encode_plan: Callable[[EncodeConfig], EncodePlan]
    decide_strict_interleave_with_prescan: Callable[..., bool]


def append_offset_aux_inputs(
    cmd: list[str],
    specs: list[EncodeOffsetInputSpec],
    *,
    start_input_index: int,
) -> tuple[int, dict[tuple[Path, int, str], tuple[int, int]]]:
    next_input_index = int(start_input_index)
    input_by_key: dict[tuple[str, int, int, str], int] = {}
    remap: dict[tuple[Path, int, str], tuple[int, int]] = {}

    for spec in specs:
        input_key = (
            str(spec.input_path),
            int(spec.input_stream_index),
            int(spec.offset_ms),
            str(spec.map_key[2]),
        )
        input_idx = input_by_key.get(input_key)
        if input_idx is None:
            if int(spec.offset_ms) > 0:
                cmd.extend(["-itsoffset", _offset_seconds_plan(spec.offset_ms)])
                append_ffmpeg_input_args(cmd, spec.input_path)
            else:
                cmd.extend(["-ss", _offset_seconds_plan(spec.offset_ms)])
                append_ffmpeg_input_args(cmd, spec.input_path)
            input_idx = next_input_index
            input_by_key[input_key] = input_idx
            next_input_index += 1

        remap[spec.map_key] = (int(input_idx), int(spec.input_stream_index))

    if any(spec.offset_ms < 0 for spec in specs):
        # Un sous-titre copié après recherche peut garder un horodatage négatif
        # (audio : copied_audio_cut_args) : il ne doit pas décaler les autres pistes.
        cmd.extend(["-avoid_negative_ts", "disabled"])
    return next_input_index, remap


class EncodeMultisourceSyncService:
    def __init__(self, callbacks: EncodeMultisourceSyncCallbacks) -> None:
        self._cb = callbacks

    def strict_interleave(
        self,
        *,
        config: EncodeConfig,
        all_sources: list[Path],
        plan: EncodePlan | None = None,
    ) -> bool:
        """Entrelacement strict du muxage final : pistes d'une autre source que la vidéo et sous-titres."""
        cb = self._cb
        if len({Path(source) for source in all_sources}) < 2:
            return False
        encode_plan = plan or cb.build_encode_plan(config)
        sync_analysis = encode_plan.sync_analysis
        if not sync_analysis.enabled:
            return False
        if sync_analysis.offset_requires_file_fallback:
            cb.log("INFO", "Décalage sur piste étrangère détecté : entrelacement strict activé.")
            return True
        if sync_analysis.needs_subtitle_prescan and sync_analysis.probe_remux_config is not None:
            cb.log("INFO", "Pré-scan ffprobe des sous-titres (décision interleave strict)…")
            return bool(cb.decide_strict_interleave_with_prescan(
                sync_analysis.probe_remux_config,
                log_cb=cb.log,
            ))
        if sync_analysis.strict_interleave_without_prescan:
            cb.log(
                "WARNING",
                "Pré-scan sous-titres indisponible en mode copy_subtitles ; "
                "entrelacement strict activé par sécurité.",
            )
            return True
        return False


def append_strict_interleave_mux_flags(cmd: list[str]) -> None:
    _common_append_strict_interleave_mux_flags(cmd)
