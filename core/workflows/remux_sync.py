"""Remux multi-source : décision d'entrelacement strict et nettoyage des fichiers temporaires."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from core.runner import TaskSignals
from core.workdir import remove_path
from core.workflows.remux_models import RemuxConfig
from core.workflows.remux_mapping import MappedTrack, needs_strict_interleave, requires_file_sync_fallback_for_offsets


def decide_strict_interleave_with_prescan(
    config: RemuxConfig,
    *,
    resolve_mapped_tracks: Callable[[RemuxConfig], list[MappedTrack]],
    log_cb: Callable[[str, str], None],
) -> bool:
    mapped_tracks = resolve_mapped_tracks(config)
    if requires_file_sync_fallback_for_offsets(mapped_tracks):
        log_cb(
            "INFO",
            "Décalage sur piste étrangère détecté : entrelacement strict activé.",
        )
        return True

    base_risk = needs_strict_interleave(mapped_tracks)
    if not base_risk:
        return False

    log_cb(
        "INFO",
        "Piste audio étrangère + sous-titres détectés : interleave strict activé.",
    )
    return True


def bind_temp_cleanup(signals: TaskSignals, cleanup_paths: list[Path]) -> None:
    if not cleanup_paths:
        return

    done = {"cleaned": False}

    def _cleanup(*_args) -> None:
        if done["cleaned"]:
            return
        done["cleaned"] = True
        for path in cleanup_paths:
            try:
                remove_path(path)
            except OSError:
                pass

    # Hook terminal direct : exécuté avant la notification différée qui clôt
    # l'attente (boucle CLI). Des slots Qt ordinaires, postés après cette
    # notification, pouvaient ne jamais être traités → dossiers résiduels.
    signals.connect_terminal(finished=_cleanup, failed=_cleanup, cancelled=_cleanup, direct=True)


__all__ = [
    "bind_temp_cleanup",
    "decide_strict_interleave_with_prescan",
    "requires_file_sync_fallback_for_offsets",
]
