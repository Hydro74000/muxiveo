"""Écoute du Synchro Studio, sans Qt : pistes au choix et extrait de la sortie prévue.

Un extrait part de l'instant affiché par le studio (axe de la référence, ou de la sortie en position absolue), placé dans
la sortie comme la référence l'y sera ; la piste choisie y est rendue telle que la sortie la contiendra
(:mod:`core.workflows.listen_placement`), les répliques affichées sont celles de la sortie au même instant.
"""
from __future__ import annotations

import subprocess
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from core.bluray import require_bluray_opens
from core.i18n import translate_text
from core.runner import TaskCancelledError
from core.subprocess_utils import run_cancellable_capture, subprocess_text_kwargs
from core.subtitles.cues import SubtitleCue
from core.workflows.listen_placement import ListenPlacement, ListenPlan, ListenResolver, TrackKey
from core.workflows.remux_models import RemuxError
from core.workflows.sync_audio_window import window_audio_command
from core.workflows.sync_calibration import SyncCalibration
from core.workflows.sync_links import same_applied_sync

#: Durées d'écoute proposées (s).
LISTEN_DURATIONS_S = (15, 30, 60)
#: Délai (s) du rendu d'un extrait (recherche dans un fichier sans index comprise).
_RENDER_TIMEOUT_S = 180


@dataclass(frozen=True)
class ListenTrack:
    """Piste audio proposée à l'écoute."""

    key: TrackKey
    label: str
    badges: tuple[str, ...] = ()

    @property
    def text(self) -> str:
        return " — ".join((self.label, *self.badges))


def _planned_sync(position: SyncCalibration) -> str:
    """Synchro prévue en quelques mots ; vide : piste laissée à sa place."""
    shift = round(position.segments[0].shift_ms)
    parts = [f"{shift:+d} ms"] if shift else []
    if position.cuts_count:
        parts.append(translate_text("1 coupure") if position.cuts_count == 1
                     else translate_text("{count} coupures", count=position.cuts_count))
    if position.active_cadence is not None:
        parts.append(translate_text("cadence"))
    return ", ".join(parts)


def _badges(plan: ListenPlan, key: TrackKey) -> tuple[str, ...]:
    badges = [translate_text(role) for role, studio in (("Cible", plan.target), ("Référence", plan.reference))
              if key == studio]
    if not plan.retained(key):
        badges.append(translate_text("piste non conservée"))
    position = plan.position(key)
    if position is not None and (planned := _planned_sync(position)):
        badges.append(translate_text("synchro prévue : {sync}", sync=planned))
    if key in plan.follows and key != plan.target:
        badges.append(translate_text("suit cette synchro"))
    if position is not None and position.cadence_method_undecided:
        badges.append(translate_text("méthode à trancher (écoute indicative en atempo)"))
    return tuple(badges)


def listen_tracks(plan: ListenPlan) -> list[ListenTrack]:
    """Pistes audio chargées, celles de la sortie d'abord."""
    found = []
    for source in plan.config.sources:
        for track in source.tracks:
            if track.track_type != "audio":
                continue
            key = (source.file_index, track.entry_id)
            details = " ".join(part for part in (track.codec, track.display_info) if part)
            name = " · ".join(part for part in (Path(source.path).name, f"#{track.mkv_tid}", track.language or "und",
                                                details, track.title) if part)
            found.append(ListenTrack(key, name, _badges(plan, key)))
    return sorted(found, key=lambda item: not plan.retained(item.key))


def preferred_track(plan: ListenPlan, tracks: Sequence[ListenTrack], remembered: TrackKey | None = None) -> TrackKey | None:
    """Piste présélectionnée : la dernière écoutée pour cette cible, la cible elle-même, l'audio par défaut du fichier de
    la référence, une piste de la langue de la cible, sinon la première."""
    keys = [item.key for item in tracks]
    for wanted in (remembered, plan.target):
        if wanted in keys:
            return wanted
    beside = [key for key in keys if plan.reference is not None and key[0] == plan.reference[0]]
    if beside:
        return next((key for key in beside if plan.track(key)[1].flag_default), beside[0])
    language = plan.track(plan.target)[1].language if plan.target is not None and plan.has(plan.target) else ""
    return next((key for key in keys if language and plan.track(key)[1].language == language), keys[0] if keys else None)


@dataclass(frozen=True)
class Listening:
    """Extrait de la sortie : piste entendue, départ et durée en sortie, place des pistes du studio.

    ``reference`` : place de la référence (``None`` : studio sans référence) ; ``absolute`` : axe du studio = axe de
    sortie ; ``resumed`` : instant demandé retiré de la sortie, l'extrait part de la reprise qui suit ; ``refused`` :
    motif pour lequel le lancement de la sortie prévue serait refusé, quelle que soit la piste en cause."""

    audio: ListenPlacement
    start_ms: float
    duration_ms: float
    reference: ListenPlacement | None = None
    target: ListenPlacement | None = None
    absolute: bool = False
    resumed: bool = False
    refused: str = ""

    @property
    def draft(self) -> str:
        """Motif pour lequel la sortie ne sera pas celle de l'extrait (synchro refusée au lancement) ; vide sinon."""
        return next((place.draft for place in (self.audio, self.reference, self.target) if place and place.draft),
                    self.refused)

    def view_ms(self, elapsed_ms: float) -> float:
        """Instant de l'axe du studio après ``elapsed_ms`` de lecture."""
        moment = self.start_ms + elapsed_ms
        return moment if self.absolute or self.reference is None else self.reference.view_ms(moment)

    def shown(self, placement: ListenPlacement | None,
              cues: Sequence[SubtitleCue]) -> list[tuple[float, float, SubtitleCue]]:
        """Répliques affichées pendant l'extrait : (début, fin) depuis son départ."""
        if placement is None:
            return []
        return [(start - self.start_ms, stop - self.start_ms, cue) for cue in cues
                for start, stop in placement.shown(cue.start_ms, cue.end_ms)
                if stop > self.start_ms and start < self.start_ms + self.duration_ms]


def _studio_placements(resolver: ListenResolver, plan: ListenPlan,
                       cancel_cb: Callable[[], bool] | None) -> tuple[ListenPlacement | None, ListenPlacement | None]:
    """Places de la référence et de la cible sous-titre (une cible audio n'a rien à afficher)."""
    reference = (resolver.place(plan, plan.reference, cancel_cb=cancel_cb)
                 if plan.reference is not None and plan.has(plan.reference) else None)
    target = (resolver.place(plan, plan.target, cancel_cb=cancel_cb)
              if plan.target is not None and plan.has(plan.target)
              and plan.track(plan.target)[1].track_type == "subtitle" else None)
    return reference, target


def prepare_listening(resolver: ListenResolver, plan: ListenPlan, key: TrackKey, view_ms: float, duration_ms: float, *,
                      cancel_event: threading.Event | None = None) -> Listening:
    """Extrait de ``duration_ms`` de la piste ``key`` à partir de l'instant ``view_ms`` du studio."""
    cancel_cb = cancel_event.is_set if cancel_event is not None else None
    for path in {plan.track(item)[0] for item in (key, plan.reference, plan.target) if item is not None and plan.has(item)}:
        require_bluray_opens(resolver.ffprobe, path, cancel_event=cancel_event)
    audio = resolver.place(plan, key, cancel_cb=cancel_cb)
    reference, target = _studio_placements(resolver, plan, cancel_cb)
    start_ms, played = ((view_ms, True) if plan.absolute or reference is None else reference.output_ms(view_ms))
    return Listening(audio, max(0.0, start_ms), duration_ms, reference, target, plan.absolute, not played,
                     resolver.refusal(plan, cancel_cb=cancel_cb))


def refreshed(listening: Listening, resolver: ListenResolver, plan: ListenPlan, key: TrackKey, *,
              cancel_event: threading.Event | None = None) -> Listening:
    """Même extrait replacé d'après un nouveau plan (réglage pendant la lecture) : son entendu, pistes du studio,
    refus. Une autre piste peut déplacer le son (origine d'une source à discontinuités) : :func:`sound_moved`."""
    cancel_cb = cancel_event.is_set if cancel_event is not None else None
    reference, target = _studio_placements(resolver, plan, cancel_cb)
    return replace(listening, audio=resolver.place(plan, key, cancel_cb=cancel_cb), reference=reference, target=target,
                   refused=resolver.refusal(plan, cancel_cb=cancel_cb))


def _placed_alike(first: ListenPlacement | None, second: ListenPlacement | None) -> bool:
    """Même rendu : synchro appliquée identique (pas la confiance d'une mesure), même piste, même axe, même fondu."""
    if first is None or second is None:
        return first is second
    return (same_applied_sync(first.calibration, second.calibration)
            and (first.axis_ms, first.audio, first.crossfade_ms) == (second.axis_ms, second.audio, second.crossfade_ms))


def sound_moved(before: Listening, after: Listening) -> bool:
    """L'extrait rendu n'est plus celui de la sortie : son placé autrement, ou départ (place de la référence)."""
    return not _placed_alike(before.audio, after.audio) or (
        not before.absolute and not _placed_alike(before.reference, after.reference))


def _moved(before: ListenPlan, after: ListenPlan, keys: Sequence[TrackKey | None]) -> bool:
    """Une des pistes change-t-elle de place (synchro appliquée, pas la confiance d'une mesure) ?"""
    for key in keys:
        if key is not None:
            first, second = before.position(key), after.position(key)
            if first is None or second is None:
                if first is not second:
                    return True
            elif not same_applied_sync(first, second):
                return True
    return False


def listening_moved(before: ListenPlan, after: ListenPlan, key: TrackKey) -> bool:
    """Le plan ``after`` place-t-il autrement le son écouté, ou son départ (position de la référence) ?"""
    return ((before.config.sync_mode, before.absolute) != (after.config.sync_mode, after.absolute)
            or _moved(before, after, [key] if before.absolute else [key, before.reference]))


def excerpt_command(ffmpeg: str, listening: Listening, output: Path | str) -> list[str]:
    """Commande du rendu de l'extrait (WAV stéréo)."""
    track = listening.audio.audio
    if track is None:
        raise RemuxError("Aucune piste audio à écouter.")
    return window_audio_command(ffmpeg, track, listening.audio.calibration, listening.start_ms, listening.duration_ms,
                                crossfade_ms=listening.audio.crossfade_ms,
                                output_args=["-ac", "2", "-c:a", "pcm_s16le", str(output)])


def render_excerpt(command: list[str], *, cancel_event: threading.Event | None = None) -> None:
    """Exécute le rendu d'un extrait ; ``TaskCancelledError`` si l'écoute est abandonnée, ``RemuxError`` en échec."""
    def check_cancelled() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCancelledError()

    try:
        run_cancellable_capture(command, cancel_cb=cancel_event.is_set if cancel_event is not None else None,
                                check_cancelled=check_cancelled, check=True, timeout=_RENDER_TIMEOUT_S,
                                **subprocess_text_kwargs())
    except subprocess.CalledProcessError as exc:
        raise RemuxError(str(exc.stderr or exc).strip()) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise RemuxError(str(exc)) from exc


__all__ = ["LISTEN_DURATIONS_S", "ListenTrack", "Listening", "excerpt_command", "listen_tracks", "listening_moved",
           "preferred_track", "prepare_listening", "refreshed", "render_excerpt", "sound_moved"]
