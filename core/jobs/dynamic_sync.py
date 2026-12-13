"""Analyse de synchro automatique d'une source donneuse face à la référence (audio, sinon sous-titres)."""

from __future__ import annotations

import threading
from typing import Any

from core.jobs.source_sync import measure_pair
from core.workflows.audio_sync_scan import AudioSyncScanner
from core.workflows.sync_ownership import MeasuredSync, first_eligible_subtitle, subtitle_sync_eligible


def perform_dynamic_sync(
    sources: list[Any],
    tracks: list[Any],
    config: Any,
    options: Any,
    logger: Any,
    cancel_event: threading.Event | None = None,
) -> MeasuredSync | None:
    """Analyse dynamiquement les sources pour déterminer le décalage (audio ou sous-titres) ; la mesure garde
    sa nature jusqu'à son application (``apply_measured_sync``)."""
    if len(sources) < 2:
        return None
    ref_source = sources[0]
    donor_source = sources[1]

    ref_audio = next((t for t in ref_source.tracks if t.track_type == "audio"), None)
    # Choix automatiques : sous-titres éligibles à la mesure seulement (jamais un sous-titre image).
    ref_sub = first_eligible_subtitle(ref_source.tracks)

    donor_tracks = [t for t in donor_source.tracks if t.enabled]
    target_audio = next((t for t in donor_tracks if t.track_type == "audio"), None)
    sync_audio = None
    if ref_audio is not None and ref_audio.language:
        sync_audio = next((t for t in donor_source.tracks if t.track_type == "audio" and t.language == ref_audio.language), None)
    if sync_audio is None:
        sync_audio = target_audio
    target_sub = first_eligible_subtitle(donor_tracks)

    # 1. Audio vs Audio si disponible
    if sync_audio and ref_audio:
        # Analyseur lu dans ce module à chaque appel (remplaçable par les tests).
        calibration = measure_pair(ref_source, ref_audio, donor_source, sync_audio, kind="audio", mode="auto",
                                   config=config, options=options, logger=logger, audio_scanner=AudioSyncScanner,
                                   cancel_event=cancel_event)
        return (MeasuredSync(calibration, "audio", sync_audio, reference_track=ref_audio)
                if calibration is not None else None)

    # 2. Sous-titre donneur si pas d'audio : référence sous-titre éligible (même langue d'abord), sinon audio
    #    (mesure acoustique).
    if target_sub:
        same_language = next((track for track in ref_source.tracks if subtitle_sync_eligible(track)
                              and target_sub.language and track.language == target_sub.language), None)
        reference_track = same_language or (ref_sub if ref_sub is not None else ref_audio)
        if reference_track is not None:
            calibration = measure_pair(ref_source, reference_track, donor_source, target_sub, kind="subtitle",
                                       mode="auto", config=config, options=options, logger=logger,
                                       cancel_event=cancel_event)
            return (MeasuredSync(calibration, "subtitle", target_sub, reference_track=reference_track)
                    if calibration is not None else None)

    logger.emit("warning", f"Aucune paire de pistes compatible trouvée pour la synchronisation automatique de {donor_source.path.name}.")
    return None
