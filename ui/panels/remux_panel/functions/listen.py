"""Plan d'écoute du Synchro Studio au Conteneur : sortie telle qu'elle serait si le studio était validé."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from core.workflows.listen_placement import ListenPlan, TrackKey
from core.workflows.remux_models import TrackEntry
from core.workflows.remux_sync_rewrite import SyncRewriteSettings
from core.workflows.sync_links import same_applied_sync
from core.workflows.sync_ownership import shifted
from core.workflows.sync_panel_state import StudioAction, decide
from ui.panels.remux_panel.functions.config_builder import current_config

if TYPE_CHECKING:
    from ui.panels.remux_panel.panel import RemuxPanel

#: Sortie supposée quand aucun fichier de sortie n'est encore choisi (seule l'extension compte).
_DEFAULT_OUTPUT = "muxiveo.mkv"


def listen_plan(panel: RemuxPanel, action: StudioAction, target: TrackEntry,
                reference: TrackEntry | None) -> ListenPlan | None:
    """Configuration courante dont la synchro est celle que l'action déciderait ; rien n'est modifié ni journalisé."""
    config = current_config(panel, output_fallback=_DEFAULT_OUTPUT)
    if config is None:
        return None
    state = panel._capture_sync_state()
    decision = decide(state, action)
    decided = {track.entry_id: track for track in decision.state.tracks}
    panel._reflect_own_sync_markers(list(decided.values()), decision.state.own_ids)
    config = replace(
        config, sync_calibrations=dict(decision.state.calibrations),
        sources=[replace(source, tracks=[decided.get(track.entry_id, track) for track in source.tracks])
                 for source in config.sources],
    )
    index = {source.id: number for number, source in enumerate(panel._source_files)}

    def key(entry: TrackEntry | None) -> TrackKey | None:
        return (index[entry.file_id], entry.entry_id) if entry is not None and entry.file_id in index else None

    # Pistes audio déplacées avec la cible : celles qu'un même réglage, décalé d'une seconde, place autrement.
    moved = decide(state, replace(action, measured=shifted(action.measured, 1000.0))).positions
    before = decision.positions
    follows = frozenset(
        (index[entry.file_id], entry_id) for entry_id, position in (before.audio if before is not None else {}).items()
        if moved is not None and entry_id in moved.audio and not same_applied_sync(position, moved.audio[entry_id])
        and (entry := decided.get(entry_id)) is not None and entry.file_id in index
    )
    return ListenPlan(config, SyncRewriteSettings.from_config(panel._config), target=key(target),
                      reference=key(reference), follows=follows)


def current_listen_plan(panel: RemuxPanel, entry_id: str) -> ListenPlan | None:
    """Sortie telle qu'elle est réglée maintenant (copies détachées), pour l'aperçu des répliques de ``entry_id`` ;
    ``None`` : piste retirée."""
    config = current_config(panel, output_fallback=_DEFAULT_OUTPUT)
    tracks = {track.entry_id: track for track in panel._track_table.snapshot_tracks()}
    if config is None or entry_id not in tracks:
        return None
    config = replace(config, sources=[
        replace(source, tracks=[tracks.get(track.entry_id, track) for track in source.tracks])
        for source in config.sources])
    target = next(((source.file_index, entry_id) for source in config.sources
                   if any(track.entry_id == entry_id for track in source.tracks)), None)
    return None if target is None else ListenPlan(config, SyncRewriteSettings.from_config(panel._config), target=target)


__all__ = ["current_listen_plan", "listen_plan"]
