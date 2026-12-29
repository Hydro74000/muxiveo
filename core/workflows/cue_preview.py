"""Aperçu d'une réplique sur la sortie prévue, sans Qt : image de la vidéo à son début, extrait qui la déborde de deux
secondes de chaque côté avec le son prévu. Placement : celui de l'écoute (:mod:`core.workflows.listen_placement`)."""
from __future__ import annotations

import tempfile
import threading
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from core.bluray import require_bluray_opens
from core.i18n import translate_text
from core.subtitles.cues import SubtitleCue
from core.workflows.hdr_preview import tonemap_filter
from core.workflows.listen_placement import ListenPlacement, ListenPlan, ListenResolver, TrackKey
from core.workflows.listen_session import Listening, excerpt_command, render_excerpt
from core.workflows.listen_video import ListenVideo, excerpt_start, video_excerpt_command, video_still_command
from core.workflows.remux_models import RemuxConfig, RemuxError, SourceInput, tracks_from_file_info
from core.workflows.sync_calibration import SyncCalibration

if TYPE_CHECKING:
    from core.inspector import FileInfo

#: Extrait : temps joué avant et après la réplique, durée maximale (ms).
MARGIN_MS = 2_000.0
MAX_MS = 30_000.0
#: Images et extraits gardés (≈ 1 Mio chacun).
_KEPT_FILES = 24
#: Piste seule, sans sortie connue.
UNPLACED = ListenPlacement(SyncCalibration.linear(0.0))


def file_listen_plan(info: FileInfo, stream: int) -> ListenPlan | None:
    """Sortie d'un fichier ouvert directement : ses vidéos, ses pistes audio et la piste ``stream`` à leur place."""
    tracks = tracks_from_file_info(info)
    target = next((track for track in tracks if int(track.mkv_tid) == stream), None)
    if target is None:
        return None
    kept = [track for track in tracks if track is target or track.track_type != "subtitle"]
    config = RemuxConfig(sources=[SourceInput(path=Path(info.path), file_index=0, tracks=kept)],
                         output=Path("muxiveo.mkv"),
                         track_order=[(0, int(track.mkv_tid), track.entry_id) for track in kept])
    return ListenPlan(config, target=(0, target.entry_id))


def planned_sound(plan: ListenPlan) -> TrackKey | None:
    """Piste audio de la sortie entendue avec la réplique : dans sa langue, sinon celle par défaut, sinon la première."""
    found = [((source.file_index, track.entry_id), track) for source in plan.config.sources for track in source.tracks
             if track.track_type == "audio" and plan.retained((source.file_index, track.entry_id))]
    language = plan.track(plan.target)[1].language if plan.target is not None and plan.has(plan.target) else ""
    for wanted in (lambda track: bool(language) and track.language == language, lambda track: track.flag_default,
                   lambda _track: True):
        for key, track in found:
            if wanted(track):
                return key
    return None


@dataclass(frozen=True)
class Moment:
    """Réplique montrée : bornes sur son axe de lecture."""

    start_ms: float
    end_ms: float

    def output(self, placement: ListenPlacement) -> tuple[float, float]:
        """Plage de la sortie : première à dernière image où elle est affichée ; non jouée : instant où elle aurait
        commencé."""
        shown = placement.shown(self.start_ms, self.end_ms)
        if shown:
            return shown[0][0], shown[-1][1]
        at_ms = max(0.0, placement.output_ms(self.start_ms)[0])
        return at_ms, at_ms


@dataclass(frozen=True)
class CuePicture:
    """Image (``path``, ``None`` : noire) ou extrait de la sortie à partir de ``start_ms``. ``display`` : taille affichée
    de la vidéo (``None`` : aucune) ; ``sound`` : son seul de l'extrait ; ``message`` : ce qui manque, et pourquoi."""

    placement: ListenPlacement
    start_ms: float
    path: Path | None = None
    display: tuple[int, int] | None = None
    message: str = ""
    duration_ms: float = 0.0
    sound: Path | None = None

    @property
    def video(self) -> bool:
        """L'extrait contient des images."""
        return self.path is not None and self.path != self.sound

    @property
    def notes(self) -> str:
        """Ce qui distingue l'aperçu de la sortie ; vide : rien."""
        draft = translate_text("aperçu indicatif : la synchro ne sera pas appliquée telle quelle ({reason})",
                               reason=translate_text(self.placement.draft)) if self.placement.draft else ""
        text = " • ".join(filter(None, (self.message, draft)))
        return text[:1].upper() + text[1:]


def shown_cues(placement: ListenPlacement, cues: Sequence[SubtitleCue], start_ms: float,
               end_ms: float) -> list[tuple[float, float, SubtitleCue]]:
    """Répliques affichées entre deux instants de la sortie : (début, fin) depuis le premier."""
    return [(low - start_ms, high - start_ms, cue) for cue in cues
            for low, high in placement.shown(cue.start_ms, cue.end_ms) if high > start_ms and low < end_ms]


class CuePreviewRenderer:
    """Images et extraits d'une session d'édition, dans un dossier temporaire ; un rendu à la fois."""

    def __init__(self, ffmpeg: str, ffprobe: str) -> None:
        self._ffmpeg = ffmpeg
        self._resolver = ListenResolver(ffmpeg, ffprobe)
        self._folder = tempfile.TemporaryDirectory(prefix="muxiveo-apercu-", ignore_cleanup_errors=True)
        self._files: OrderedDict[tuple[str, ...], Path] = OrderedDict()
        self._count = 0
        self._lock = threading.Lock()

    def close(self) -> None:
        """Fichiers effacés, une fois le rendu en cours arrêté."""
        with self._lock:
            self._folder.cleanup()

    # ── Rendus ──────────────────────────────────────────────────────────────────────────────────────────────────
    def still(self, plan: ListenPlan, moment: Moment, cancel: threading.Event) -> CuePicture:
        """Image affichée au début de la réplique."""
        with self._lock:
            placement = self._place(plan, cancel)
            at_ms = moment.output(placement)[0]
            video, message = self._video(plan, cancel)
            picture = CuePicture(placement, at_ms, display=video.display_size if video else None, message=message)
            placed = excerpt_start(video, at_ms, 1.0) if video is not None else None
            if video is None or placed is None:
                return picture
            try:
                return replace(picture, path=self._still(video, placed[0], cancel))
            except RemuxError as exc:
                return replace(picture, message=_missing("Vidéo indisponible : {err}", exc))

    def excerpt(self, plan: ListenPlan, moment: Moment, cancel: threading.Event) -> CuePicture:
        """Extrait de la sortie autour de la réplique, muet si elle n'a pas de son."""
        with self._lock:
            placement = self._place(plan, cancel)
            first, last = moment.output(placement)
            start_ms = max(0.0, first - MARGIN_MS)
            duration_ms = min(MAX_MS, last + MARGIN_MS - start_ms)
            sound, silent = self._sound(plan, start_ms, duration_ms, cancel)
            video, message = self._video(plan, cancel)
            message = " • ".join(filter(None, (message, silent)))
            result = CuePicture(placement, start_ms, sound, video.display_size if video else None, message, duration_ms,
                                sound)
            placed = excerpt_start(video, start_ms, duration_ms) if video is not None else None
            if video is None or placed is None:
                return result
            try:
                frame_s = self._resolver.video_frame_s(video, placed[0], cancel_cb=cancel.is_set)
            except RemuxError:
                frame_s = None  # image du départ introuvable : la recherche commence à l'instant demandé
            command = video_excerpt_command(self._ffmpeg, video, start_ms, duration_ms, "", audio=sound,
                                            tonemap=self._tonemap(video, cancel), frame_s=frame_s)
            try:
                return replace(result, path=self._file(command, ".mkv", cancel)) if command else result
            except RemuxError as exc:
                return replace(result, display=None, message=" • ".join(
                    filter(None, (_missing("Vidéo indisponible : {err}", exc), silent))))

    def _place(self, plan: ListenPlan, cancel: threading.Event) -> ListenPlacement:
        if plan.target is None or not plan.has(plan.target):
            return UNPLACED
        require_bluray_opens(self._resolver.ffprobe, plan.track(plan.target)[0], cancel_event=cancel)
        return self._resolver.place(plan, plan.target, cancel_cb=cancel.is_set)

    def _video(self, plan: ListenPlan, cancel: threading.Event) -> tuple[ListenVideo | None, str]:
        try:
            return self._resolver.video(plan, cancel_cb=cancel.is_set), ""
        except RemuxError as exc:
            return None, _missing("Vidéo indisponible : {err}", exc)

    def _tonemap(self, video: ListenVideo, cancel: threading.Event) -> str:
        return tonemap_filter(self._ffmpeg, video.hdr, cancel_cb=cancel.is_set)

    def _still(self, video: ListenVideo, raw_s: float, cancel: threading.Event) -> Path | None:
        tonemap = self._tonemap(video, cancel)
        path = self._file(video_still_command(self._ffmpeg, video, raw_s, "", tonemap=tonemap), ".png", cancel)
        if path is not None:
            return path
        # Aucune image aussitôt après cet instant : celle encore affichée, s'il y en a une.
        frame_s = self._resolver.video_frame_s(video, raw_s, cancel_cb=cancel.is_set)
        return None if frame_s is None else self._file(
            video_still_command(self._ffmpeg, video, frame_s, "", tonemap=tonemap, exact=True), ".png", cancel)

    def _sound(self, plan: ListenPlan, start_ms: float, duration_ms: float, cancel: threading.Event) -> tuple[Path, str]:
        """Son de la sortie pendant l'extrait, et motif de son absence (silence de même durée)."""
        key, message = planned_sound(plan), ""
        if key is not None:
            try:
                audio = self._resolver.place(plan, key, cancel_cb=cancel.is_set)
                path = self._file(excerpt_command(self._ffmpeg, Listening(audio, start_ms, duration_ms), ""), ".wav",
                                  cancel)
                if path is not None:
                    return path, ""
            except RemuxError as exc:
                message = _missing("Son indisponible : {err}", exc)
        silence = self._file([self._ffmpeg, "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
                              "anullsrc=r=48000:cl=stereo", "-t", f"{duration_ms / 1000:.6f}", "-c:a", "pcm_s16le", ""],
                             ".wav", cancel)
        if silence is None:
            raise RemuxError("Extrait non produit.")
        return silence, message

    def _file(self, command: list[str], suffix: str, cancel: threading.Event) -> Path | None:
        """Fichier produit par ``command`` (sortie en dernier), rendu une fois ; ``None`` : aucune image écrite."""
        key = tuple(command)
        path = self._files.get(key)
        if path is None:
            self._count += 1
            path = Path(self._folder.name) / f"{self._count}{suffix}"
            try:
                render_excerpt([*command[:-1], str(path)], cancel_event=cancel)
            except BaseException:
                _remove(path)
                raise
            if not path.is_file():
                return None
            self._files[key] = path
            while len(self._files) > _KEPT_FILES:
                _remove(self._files.popitem(last=False)[1])
        self._files.move_to_end(key)
        return path


def _missing(text: str, error: Exception) -> str:
    return translate_text(text, err=translate_text(str(error)))


def _remove(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass  # encore ouvert par le lecteur (Windows) : effacé avec le dossier


__all__ = ["CuePicture", "CuePreviewRenderer", "MARGIN_MS", "MAX_MS", "Moment", "UNPLACED",
           "file_listen_plan", "planned_sound", "shown_cues"]
