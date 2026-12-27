"""Encode workflow preparation/orchestration runner."""

from __future__ import annotations

import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from core.workdir import ProcessWorkDir, capture_process_work_dir
from typing import Callable

from PySide6.QtCore import Qt

from core.runner import TaskCancelledError, TaskSignals
from core.workflows.encode.hdr10plus_output import generates_hdr10plus
from core.workflows.encode.models import EncodeConfig, EncodeError
from core.workflows.encode.mux_backend import PIPELINE_FFMPEG_DIRECT, PIPELINE_MULTI_VIDEO, EncodeMuxDecision
from core.workflows.encode.planning.plan_models import EncodePlan
from core.workflows.encode.runtime.storage_guard import disk_full_error
from core.workflows.common.metadata import duplicate_default_track_warnings, output_track_label


@dataclass(frozen=True)
class EncodePreparationRunnerCallbacks:
    run_with_preparation: Callable[..., TaskSignals]
    validate_config: Callable[[EncodeConfig], list[str]]
    check_cancelled: Callable[[TaskSignals | None], None]
    log_workflow_type: Callable[[str], None]
    log_step: Callable[[int, str], None]
    log: Callable[[str, str], None]
    prepare_attachment_config: Callable[..., tuple[EncodeConfig, Path | None]]
    prepare_process_work_dir: Callable[..., Path]
    relocate_tmdb_covers_to_process_dir: Callable[..., list[Path]]
    download_tmdb_cover: Callable[..., Path]
    is_multi_video: Callable[[EncodeConfig], bool]
    #: Normalisation HDR dynamique ; ``dry_run=True`` (aperçu) : journal muet, HDR10 P5 différé.
    normalize_dynamic_hdr_multi: Callable[..., EncodeConfig]
    normalize_dynamic_hdr_config: Callable[..., EncodeConfig]
    is_video_passthrough: Callable[[EncodeConfig], bool]
    wants_dynamic_hdr_copy: Callable[[EncodeConfig], bool]
    wants_dovi_profile_normalization: Callable[[EncodeConfig], bool]
    needs_metadata_inject: Callable[[EncodeConfig], bool]
    #: Prévision d'espace disque au journal, avant toute écriture (n'arrête jamais le job).
    report_storage_forecast: Callable[..., None]
    build_encode_plan: Callable[[EncodeConfig], EncodePlan]
    bind_output_hooks: Callable[..., None]
    run_multi_video_pipeline: Callable[..., TaskSignals]
    run_with_metadata_inject: Callable[..., TaskSignals]
    run_direct_output: Callable[..., TaskSignals]
    #: Sélection du backend de muxage final (lot 2). None → FFmpeg historique.
    select_mux_backend: Callable[[EncodeConfig], EncodeMuxDecision] | None = None
    #: Interpolation RIFE sur une piste unique sans injection : encode vidéo
    #: découpé (pipeline multi-pistes) au lieu de la commande FFmpeg directe.
    needs_split_video_encode: Callable[[EncodeConfig], bool] | None = None
    #: Avertissements non bloquants (paramètres avancés, HDR), signalés en WARN.
    config_warnings: Callable[[EncodeConfig], list[str]] | None = None
    #: Renseigne le transfert couleur source des pistes vidéo (sortie HDR, VUI).
    resolve_source_color_transfer: Callable[[EncodeConfig], EncodeConfig] | None = None
    #: Sous-profil Dolby Vision et conversion P5 (avant validation, matrice V30).
    resolve_dovi_sources: Callable[..., EncodeConfig] | None = None
    #: Préparation Dolby Vision au lancement (repli dovi_tool, RPU P5, sonde NVEncC).
    prepare_dovi_sources: Callable[..., EncodeConfig] | None = None
    #: GUI : dossier de travail à garder en cas d'échec, jusqu'à la décision de l'utilisateur.
    request_failed_work_dir_retention: Callable[[ProcessWorkDir], None] | None = None
    #: Échec : True si le dossier de travail est gardé pour l'utilisateur (rien à supprimer).
    retain_failed_work_dir: Callable[[list[Path]], bool] | None = None


class EncodePreparationRunner:
    """Coordinates workspace preparation before delegating to encode runtimes."""

    def __init__(self, callbacks: EncodePreparationRunnerCallbacks) -> None:
        self._cb = callbacks

    def run_async_preparation(self, config: EncodeConfig, *, retain_failed_work_dir: bool = False) -> TaskSignals:
        signals = TaskSignals()
        retain_kwargs = {"retain_failed_work_dir": True} if retain_failed_work_dir else {}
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
                if signals._cancel_event.is_set():
                    raise TaskCancelledError()

                inner = self._cb.run_with_preparation(
                    config,
                    validate=False,
                    prep_signals=signals,
                    **retain_kwargs,
                )
                active_inner["signals"] = inner

                if inner is not signals:
                    # La fin est relayée : l'arrêt doit aussi attendre les finally d'inner.
                    signals.link_workers(inner)
                    # Ce thread n'a pas de boucle Qt : une connexion automatique y
                    # serait différée puis perdue si inner finit pendant qu'il vit.
                    # Relais direct + rejeu d'une fin déjà émise avant le branchement.
                    inner.progress.connect(signals.progress.emit, Qt.ConnectionType.DirectConnection)
                    inner.connect_terminal(
                        finished=signals.finished.emit,
                        failed=signals.failed.emit,
                        cancelled=signals.cancelled.emit,
                        direct=True,
                    )

                if signals._cancel_event.is_set() and inner is not signals:
                    inner.cancel()
            except TaskCancelledError:
                signals.cancelled.emit()
            except Exception as exc:
                exc = disk_full_error(exc, config.work_dir or Path(tempfile.gettempdir()), config.output.parent) or exc
                signals.failed.emit(str(exc), exc)

        signals.watch_future(executor.submit(_task))
        executor.shutdown(wait=False)
        return signals

    def run_with_preparation(
        self,
        config: EncodeConfig,
        *,
        validate: bool,
        prep_signals: TaskSignals | None = None,
        retain_failed_work_dir: bool = False,
    ) -> TaskSignals:
        cb = self._cb
        cb.check_cancelled(prep_signals)
        if cb.resolve_dovi_sources is not None:
            config = cb.resolve_dovi_sources(config, signals=prep_signals)
        if cb.resolve_source_color_transfer is not None:
            config = cb.resolve_source_color_transfer(config)
        if validate:
            errors = cb.validate_config(config)
            if errors:
                raise EncodeError("\n".join(errors))
        cb.check_cancelled(prep_signals)

        cb.log_workflow_type("ENCODE")
        cb.log_step(1, "Validation configuration")
        cb.log("INFO", f"Encodage → {config.output.name}")
        if cb.config_warnings is not None:
            for message in cb.config_warnings(config):
                cb.log("WARN", message)

        cb.log_step(2, "Préparation workspace et attachments")
        cb.check_cancelled(prep_signals)
        work_root = config.work_dir or Path(tempfile.gettempdir())
        from core.bluray import disc_write_conflict
        from core.sidecar_output import encode_input_paths

        # Racine de travail effective (défaut compris) : jamais dans l'arborescence d'un disque lu, même sans
        # validation préalable.
        conflict = disc_write_conflict(Path(work_root) / ".muxiveo-work", encode_input_paths(config))
        if conflict:
            raise EncodeError(conflict)
        process_work_dir = cb.prepare_process_work_dir(
            work_root,
            output_path=config.output,
            fallback_name="encode_job",
        )
        owned = capture_process_work_dir(process_work_dir, root=work_root)
        if retain_failed_work_dir and owned is not None and cb.request_failed_work_dir_retention is not None:
            cb.request_failed_work_dir_retention(owned)
        try:
            return self._run_prepared(config, work_root, process_work_dir, prep_signals)
        except BaseException as exc:
            retained = (
                isinstance(exc, Exception)
                and not isinstance(exc, TaskCancelledError)
                and cb.retain_failed_work_dir is not None
                and cb.retain_failed_work_dir([process_work_dir])
            )
            if owned is not None and not retained:
                try:
                    owned.remove()
                except OSError as cleanup_exc:
                    cb.log("WARN", f"Nettoyage incomplet du workspace : {cleanup_exc}")
            raise

    def dry_run(self, config: EncodeConfig) -> EncodeConfig:
        """Décisions de la préparation, sans dossier de travail ni étape lourde (aperçu).

        Mêmes résolutions qu'au lancement : sous-profil Dolby Vision, transfert
        et profondeur source, normalisation HDR dynamique (journal muet). Restent
        réservées au lancement : sonde NVEncC P5, extraction du RPU et HDR10
        statique estimé d'une source P5.
        """
        cb = self._cb
        if cb.resolve_dovi_sources is not None:
            config = cb.resolve_dovi_sources(config)
        if cb.resolve_source_color_transfer is not None:
            config = cb.resolve_source_color_transfer(config)
        return self._normalize_dynamic_hdr(config, dry_run=True)

    def _normalize_dynamic_hdr(self, config: EncodeConfig, *, dry_run: bool = False) -> EncodeConfig:
        """Étape 3 : copies DoVi/HDR10+ confrontées à la source, replis HDR10 statiques."""
        cb = self._cb
        kwargs = {"dry_run": True} if dry_run else {}
        if cb.is_multi_video(config):
            return cb.normalize_dynamic_hdr_multi(config, **kwargs)
        if not cb.is_video_passthrough(config) or cb.wants_dovi_profile_normalization(config):
            return cb.normalize_dynamic_hdr_config(config, **kwargs)
        if cb.wants_dynamic_hdr_copy(config) and not dry_run and not generates_hdr10plus(config.video):
            cb.log(
                "INFO",
                "Codec COPY : injection DoVi/HDR10+ ignorée — "
                "métadonnées préservées par passthrough ffmpeg.",
            )
        return config

    def _run_prepared(
        self,
        config: EncodeConfig,
        work_root: Path,
        process_work_dir: Path,
        prep_signals: TaskSignals | None,
    ) -> TaskSignals:
        cb = self._cb
        cb.check_cancelled(prep_signals)
        relocated_attachments = cb.relocate_tmdb_covers_to_process_dir(
            [Path(p) for p in config.extra_attachments],
            work_root=work_root,
            process_dir=process_work_dir,
        )
        cb.check_cancelled(prep_signals)

        if config.tmdb_cover is not None:
            tmdb_url, tmdb_filename = config.tmdb_cover
            try:
                cb.check_cancelled(prep_signals)
                cb.log("INFO", f"Téléchargement cover TMDB : {tmdb_filename}")
                cover_path = cb.download_tmdb_cover(
                    tmdb_url,
                    tmdb_filename,
                    process_work_dir / "attachments",
                )
                relocated_attachments = [*relocated_attachments, cover_path]
            except Exception as exc:
                cb.log("WARN", f"Impossible de télécharger la cover TMDB : {exc}")
        cb.check_cancelled(prep_signals)

        prepared_config = replace(
            config,
            work_dir=process_work_dir,
            extra_attachments=relocated_attachments,
        )
        prepared_config, cleanup_dir = cb.prepare_attachment_config(
            prepared_config,
            work_dir=process_work_dir,
            signals=prep_signals,
        )
        cb.check_cancelled(prep_signals)

        cleanup_paths: list[Path] = []
        if cleanup_dir is not None:
            cleanup_paths.append(cleanup_dir)
        relocated_attachment_dir = process_work_dir / "attachments"
        if relocated_attachment_dir.exists():
            cleanup_paths.append(relocated_attachment_dir)
        cleanup_paths.append(process_work_dir)

        cb.report_storage_forecast(prepared_config, signals=prep_signals)
        cb.check_cancelled(prep_signals)
        if cb.prepare_dovi_sources is not None:
            prepared_config = cb.prepare_dovi_sources(
                prepared_config,
                work_dir=process_work_dir,
                signals=prep_signals,
            )
            cb.check_cancelled(prep_signals)

        cb.log_step(3, "Normalisation des options HDR dynamiques")
        cb.check_cancelled(prep_signals)
        prepared_config = self._normalize_dynamic_hdr(prepared_config)

        # Décision de backend de muxage final : prise au préflight, journalisée
        # avant toute écriture. Aucun repli après le démarrage effectif.
        cb.check_cancelled(prep_signals)
        mux_decision = (
            cb.select_mux_backend(prepared_config)
            if cb.select_mux_backend is not None
            else None
        )
        native_mux = mux_decision is not None and mux_decision.selected == "native"
        if mux_decision is not None:
            cb.log(
                "INFO",
                f"MUX_BACKEND requested={mux_decision.requested} "
                f"selected={mux_decision.selected} plan_version=1 "
                f"pipeline={mux_decision.pipeline}",
            )
            diagnostics = mux_decision.diagnostics
            if (
                not native_mux
                and mux_decision.pipeline not in {PIPELINE_FFMPEG_DIRECT, PIPELINE_MULTI_VIDEO}
                and any(getattr(offset, "calibration", None) for offset in prepared_config.track_time_offsets or [])
            ):
                # Assemblages matérialisant les calibrations (réécriture sync réelle) :
                # natif, FFmpeg direct et multi-pistes.
                raise EncodeError(
                    "Synchronisation multi-segments non prise en charge sur ce pipeline "
                    f"({mux_decision.pipeline}) : le décalage du 1er segment seul décalerait tout le fichier."
                )
            if native_mux and diagnostics:
                # Mode strict : incompatibilité signalée avant l'encodage lourd.
                raise EncodeError("\n".join(
                    f"Backend natif indisponible : {reason}." for reason in diagnostics
                ))
            if mux_decision.uses_fallback:
                cb.log(
                    "WARN",
                    "Backend natif non applicable ; repli FFmpeg : " + "; ".join(diagnostics),
                )

        cb.check_cancelled(prep_signals)
        split_video_encode = cb.needs_split_video_encode is not None and cb.needs_split_video_encode(prepared_config)
        if cb.is_multi_video(prepared_config) or split_video_encode:
            cb.log_step(
                4,
                "Routage du workflow (pipeline multi-pistes vidéo)"
                if not split_video_encode
                else "Routage du workflow (encode vidéo interpolé puis assemblage)",
            )
            plan = cb.build_encode_plan(prepared_config)
            log_default_flag_warnings(cb.log, plan)
            if prep_signals is not None:
                cb.bind_output_hooks(
                    prep_signals,
                    output=prepared_config.output,
                    cleanup_paths=cleanup_paths,
                    include_nfo=native_mux and prepared_config.write_nfo,
                )
            signals = cb.run_multi_video_pipeline(
                prepared_config,
                cleanup_paths,
                prep_signals=prep_signals,
                plan=plan,
                mux_decision=mux_decision,
            )
            if prep_signals is None or signals is not prep_signals:
                cb.bind_output_hooks(
                    signals,
                    output=prepared_config.output,
                    cleanup_paths=cleanup_paths,
                    include_nfo=native_mux and prepared_config.write_nfo,
                )
            return signals

        cb.check_cancelled(prep_signals)
        needs_inject = cb.needs_metadata_inject(prepared_config)

        if (
            native_mux
            and not needs_inject
            and getattr(mux_decision, "pipeline", "") == "ffmpeg_direct"
        ):
            # Encode direct explicitement découpé en encode puis assemblage :
            # le pipeline multi-pistes produit les MKV vidéo intermédiaires,
            # l'assembleur natif matérialise l'audio et écrit la sortie.
            cb.log_step(4, "Routage du workflow (encode découpé puis assemblage natif)")
            plan = cb.build_encode_plan(prepared_config)
            log_default_flag_warnings(cb.log, plan)
            if prep_signals is not None:
                cb.bind_output_hooks(
                    prep_signals,
                    output=prepared_config.output,
                    cleanup_paths=cleanup_paths,
                    include_nfo=prepared_config.write_nfo,
                )
            signals = cb.run_multi_video_pipeline(
                prepared_config,
                cleanup_paths,
                prep_signals=prep_signals,
                plan=plan,
                mux_decision=mux_decision,
            )
            if prep_signals is None or signals is not prep_signals:
                cb.bind_output_hooks(
                    signals,
                    output=prepared_config.output,
                    cleanup_paths=cleanup_paths,
                    include_nfo=prepared_config.write_nfo,
                )
            return signals

        cb.log_step(
            4,
            "Routage du workflow (sortie directe ou injection metadata)"
            + (" -> injection" if needs_inject else " -> sortie directe"),
        )
        cb.check_cancelled(prep_signals)
        if needs_inject:
            cb.log(
                "INFO",
                (
                    "Injection DoVi/HDR10+: pipeline fichier (pas de pipe direct outillage)."
                    if cb.wants_dynamic_hdr_copy(prepared_config)
                    else "Injection HDR statique: pipeline fichier (codec sans support natif fiable)."
                ),
            )
        cb.check_cancelled(prep_signals)

        if prep_signals is not None:
            cb.bind_output_hooks(
                prep_signals,
                output=prepared_config.output,
                cleanup_paths=cleanup_paths,
                include_nfo=native_mux and prepared_config.write_nfo,
            )

        plan = cb.build_encode_plan(prepared_config)
        log_default_flag_warnings(cb.log, plan)
        signals = (
            cb.run_with_metadata_inject(
                prepared_config,
                prep_signals=prep_signals,
                plan=plan,
                mux_decision=mux_decision,
            )
            if needs_inject
            else cb.run_direct_output(
                prepared_config,
                cleanup_paths,
                prep_signals=prep_signals,
                plan=plan,
                mux_decision=mux_decision,
            )
        )
        if prep_signals is None or signals is not prep_signals:
            cb.bind_output_hooks(
                signals,
                output=prepared_config.output,
                cleanup_paths=cleanup_paths,
                include_nfo=native_mux and prepared_config.write_nfo,
            )
        return signals


def log_default_flag_warnings(log: Callable[[str, str], None], plan: EncodePlan) -> None:
    """WARN si plusieurs pistes d'un même type sont marquées par défaut (flags inchangés)."""
    for message in duplicate_default_track_warnings(
        (
            item.track_type,
            bool(item.flags is not None and item.flags.default),
            output_track_label(position, item.language, item.name),
        )
        for position, item in enumerate(plan.track_metadata, start=1)
    ):
        log("WARN", message)
