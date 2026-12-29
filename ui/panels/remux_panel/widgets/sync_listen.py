"""Écoute du Synchro Studio : piste au choix rendue comme dans la sortie prévue, répliques affichées en même temps.

Le plan (:class:`core.workflows.listen_placement.ListenPlan`) est demandé au panneau à chaque écoute et à chaque
changement de la synchro affichée. Un changement qui déplace le son entendu, ou la référence dont dépend son départ,
arrête l'écoute ; la cible seule déplacée, l'écran des répliques suit sans nouveau rendu. Sous-titres image : extrait
vidéo de la sortie (:mod:`core.workflows.listen_video`), images incrustées à la position de lecture.
"""
from __future__ import annotations

import threading
import uuid
from collections import OrderedDict
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QSizePolicy, QWidget

from core.i18n import translate_text
from core.runner import TaskCancelledError
from core.subtitles.cues import SubtitleCue
from core.workflows.hdr_preview import tonemap_filter
from core.workflows.listen_placement import ListenPlan, ListenResolver, TrackKey
from core.workflows.listen_session import (
    LISTEN_DURATIONS_S,
    Listening,
    excerpt_command,
    listen_tracks,
    listening_moved,
    preferred_track,
    prepare_listening,
    refreshed,
    render_excerpt,
    sound_moved,
)
from core.workflows.listen_video import excerpt_start, video_excerpt_command
from core.workflows.remux_models import RemuxError
from ui.design_system import colors as _C, font_px as _font_px, scale as _scale
from ui.media_player import ExcerptPlayer
from ui.panels.remux_panel.models import ListenMemory
from ui.panels.remux_panel.theme import _play_icon, _secondary_button, _stop_icon
from ui.styles import _combo_style
from ui.widgets.cue_screen import CueScreen

#: Réglage continu du décalage : plan relu une fois posé (ms).
_PLAN_DELAY_MS = 150
#: Extraits gardés (dossier temporaire souvent en mémoire ; 60 s : 11 Mio).
_KEPT_EXCERPTS = 4


@dataclass
class _Run:
    """Écoute demandée : plan et piste, son annulation, l'extrait préparé (fil de rendu seul), l'extrait entendu."""

    plan: ListenPlan
    key: TrackKey
    cancel: threading.Event = field(default_factory=threading.Event)
    prepared: Listening | None = None
    listening: Listening | None = None
    status: str = ""
    #: Sous-titres image : taille affichée de la vidéo de l'extrait (``None`` : aucune) et motif d'une vidéo absente.
    display: tuple[int, int] | None = None
    video_message: str = ""
    #: Extrait audio de l'écoute (repli si le lecteur refuse l'extrait vidéo) ; extrait vidéo en lecture.
    audio_path: str = ""
    video_playing: bool = False


class SyncListen(QWidget):
    """Bandeau d'écoute (piste, durée, bouton) ; l'écran des répliques (``cue_screen``) est placé par le studio."""

    #: Instant de l'axe du studio en cours d'écoute (``None`` : aucune).
    playhead_changed = Signal(object)
    #: Écran des répliques affiché ou retiré.
    screen_shown = Signal(bool)
    #: Message d'état ; vide : plus rien à dire.
    status_changed = Signal(str)
    #: Échec d'une écoute (déjà affiché par ``status_changed``).
    failed = Signal(str)
    _rendered = Signal(object, object, str)
    _errored = Signal(object, str)
    _replaced = Signal(object, object)
    _noted = Signal(object, str)

    def __init__(self, parent: QWidget, *, ffmpeg: str, ffprobe: str, work_dir: Path,
                 plan: Callable[[], ListenPlan | None], start_ms: Callable[[], float],
                 memory: ListenMemory | None = None) -> None:
        """``plan`` : sortie si la synchro affichée était validée (``None`` : rien à écouter) ; ``start_ms`` : instant
        du studio d'où part l'écoute."""
        super().__init__(parent)
        self._ffmpeg = ffmpeg
        self._work_dir = Path(work_dir)
        self._read_plan = plan
        self._start_ms = start_ms
        self._memory = memory if memory is not None else ListenMemory()
        self._resolver = ListenResolver(ffmpeg, ffprobe)
        self._excerpts: OrderedDict[tuple[str, ...], Path] = OrderedDict()  # fil de rendu seul
        self._run: _Run | None = None
        self._cues: tuple[Sequence[SubtitleCue], Sequence[SubtitleCue]] = ((), ())
        self._shown: tuple[list, list] = ([], [])
        self._video_mode = False
        self._image_tracks = False
        self._sink: QObject | None = None
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sync-listen")
        self.player = ExcerptPlayer(self, ffmpeg)
        self.cue_screen = CueScreen(parent)
        self.cue_screen.hide()

        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(_scale(8))
        label = QLabel(translate_text("Écouter :"))
        label.setStyleSheet(f"color: {_C.TEXT_PRI}; font-size: {_font_px(11)}px; font-weight: 600;")
        row.addWidget(label)
        self.track_combo = QComboBox()
        self.track_combo.setStyleSheet(_combo_style())
        self.track_combo.setToolTip(translate_text("Piste audio entendue, telle que la sortie la contiendra."))
        self.track_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.track_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.track_combo.setMinimumContentsLength(24)
        self.track_combo.activated.connect(self._on_track_chosen)
        row.addWidget(self.track_combo, 1)
        self.duration_combo = QComboBox()
        self.duration_combo.setStyleSheet(_combo_style())
        for seconds in LISTEN_DURATIONS_S:
            self.duration_combo.addItem(f"{seconds} s", seconds)
        self.duration_combo.setCurrentIndex(max(0, self.duration_combo.findData(self._memory.duration_s)))
        self.duration_combo.setToolTip(translate_text("Durée de l'écoute"))
        self.duration_combo.activated.connect(self._on_duration_chosen)
        row.addWidget(self.duration_combo)
        self.side_combo = QComboBox()
        self.side_combo.setStyleSheet(_combo_style())
        for text, side in ((translate_text("Les deux"), "both"), (translate_text("Cible"), "target"),
                           (translate_text("Réf."), "reference")):
            self.side_combo.addItem(text, side)
        self.side_combo.setToolTip(translate_text("Sous-titres incrustés sur l'image"))
        self.side_combo.activated.connect(lambda _index: self.cue_screen.set_side(self.side_combo.currentData()))
        self.side_combo.hide()
        row.addWidget(self.side_combo)
        self.button = _secondary_button(translate_text("Écouter"), min_width=90, padding_h=12)
        self.button.setIcon(_play_icon())
        self.button.setEnabled(False)
        self.button.clicked.connect(self.toggle)
        row.addWidget(self.button)

        self._plan_timer = QTimer(self)
        self._plan_timer.setSingleShot(True)
        self._plan_timer.setInterval(_PLAN_DELAY_MS)
        self._plan_timer.timeout.connect(self.refresh)
        self._rendered.connect(self._on_rendered)
        self._errored.connect(self._on_errored)
        self._replaced.connect(self._on_replaced)
        self._noted.connect(self._on_noted)
        self.player.position_changed.connect(self._on_position)
        self.player.finished.connect(lambda: self.stop())
        self.player.failed.connect(self._on_player_failed)

    # ── Plan et choix ──────────────────────────────────────────────────────────────────────────────────────────
    @property
    def active(self) -> bool:
        """Écoute en préparation ou en cours."""
        return self._run is not None

    def plan_changed(self) -> None:
        """Synchro affichée changée : plan relu une fois le réglage posé."""
        self._plan_timer.start()

    def set_cues(self, reference: Sequence[SubtitleCue], target: Sequence[SubtitleCue]) -> None:
        """Répliques lues des deux pistes du studio (vide : piste sans texte) ; une piste image fait passer l'écran en
        mode vidéo."""
        self._cues = (tuple(reference), tuple(target))
        self.cue_screen.has_reference = bool(self._cues[0])
        self._update_video_mode()
        if self._run is not None and self._run.listening is not None:
            self._place_cues(self._run.listening)

    def set_image_tracks(self, present: bool, *, reference: bool = True) -> None:
        """Le studio montre une piste PGS / VobSub : mode vidéo dès l'ouverture, avant la lecture de ses images ;
        ``reference`` : le studio a une référence (choix du côté incrusté)."""
        self._image_tracks = present
        self.cue_screen.has_reference = reference
        self._update_video_mode()

    def set_converted(self, *, reference: bool, target: bool) -> None:
        """Pistes image écrites en texte : texte prévu affiché avec l'image d'origine."""
        self.cue_screen.converted = (reference, target)
        self.cue_screen.update()

    def _update_video_mode(self) -> None:
        video = self._image_tracks or any(cue.image is not None for cues in self._cues for cue in cues)
        if video != self._video_mode:
            self._video_mode = video
            self.cue_screen.set_video_mode(video)
        self.side_combo.setVisible(video and self.cue_screen.has_reference)

    def set_images(self, images: object) -> None:
        """Images des sous-titres PGS / VobSub du studio (incrustation)."""
        self.cue_screen.images = images

    def refresh(self) -> None:
        """Plan relu : pistes proposées à jour ; écoute arrêtée si le son se déplace, répliques replacées sinon."""
        self._plan_timer.stop()
        plan = self._read_plan()
        self._fill_tracks(plan)
        run = self._run
        if run is None:
            return
        if plan is None or not plan.has(run.key) or listening_moved(run.plan, plan, run.key):
            self.stop()
            return
        if plan != run.plan:  # autre piste réglée : répliques, refus, voire son (source TS) replacés à l'écart
            run.plan = plan
            self._submit(run, lambda: self._replace(run, plan))

    def _fill_tracks(self, plan: ListenPlan | None) -> None:
        tracks = listen_tracks(plan) if plan is not None else []
        wanted = self.track_combo.currentData() if self.track_combo.count() else None
        if plan is not None and wanted not in [track.key for track in tracks]:
            remembered = self._memory.tracks.get(plan.target[1]) if plan.target is not None else None
            wanted = preferred_track(plan, tracks, remembered)
        self.track_combo.clear()
        for number, track in enumerate(tracks):
            self.track_combo.addItem(track.text, track.key)
            if track.key == wanted:
                self.track_combo.setCurrentIndex(number)
        self._show_button(stop=self.active)
        self.track_combo.setEnabled(bool(tracks))

    def _on_track_chosen(self, _index: int) -> None:
        """Piste choisie : gardée pour cette cible ; écoute en cours reprise sur elle."""
        plan, key = self._read_plan(), self.track_combo.currentData()
        if plan is not None and plan.target is not None and key is not None:
            self._memory.tracks[plan.target[1]] = key
        if self.active:
            self.start()

    def _on_duration_chosen(self, _index: int) -> None:
        self._memory.duration_s = int(self.duration_combo.currentData())

    # ── Écoute ─────────────────────────────────────────────────────────────────────────────────────────────────
    def toggle(self) -> None:
        if self.active:
            self.stop()
        else:
            self.start()

    def start(self) -> None:
        """Écoute de la piste choisie depuis l'instant affiché."""
        self.stop()
        plan = self._read_plan()
        self._fill_tracks(plan)
        key = self.track_combo.currentData()
        if plan is None or key is None:
            self.status_changed.emit(translate_text("Aucune piste audio à écouter."))
            return
        run = self._run = _Run(plan, key)
        self._show_button(stop=True)
        self.status_changed.emit(translate_text("Préparation de l'extrait…"))
        view_ms, duration_ms = max(0.0, self._start_ms()), 1000.0 * int(self.duration_combo.currentData())
        self._submit(run, lambda: self._render(run, plan, view_ms, duration_ms))

    def stop(self) -> None:
        run, self._run = self._run, None
        if run is None:
            return
        run.cancel.set()
        self.player.stop()
        self.cue_screen.set_frame(None)
        self._show_screen(False)
        self._show_button(stop=False)
        self.playhead_changed.emit(None)
        self.status_changed.emit("")

    def close_session(self) -> None:
        """Fermeture du studio : lecture arrêtée, plus aucun travail (``executor`` reste à joindre)."""
        self._plan_timer.stop()
        self.stop()
        self.player.release()

    def _show_button(self, *, stop: bool) -> None:
        self.button.setText(translate_text("Arrêter") if stop else translate_text("Écouter"))
        self.button.setIcon(_stop_icon() if stop else _play_icon())
        self.button.setEnabled(stop or self.track_combo.count() > 0)

    # ── Fil de rendu ───────────────────────────────────────────────────────────────────────────────────────────
    def _submit(self, run: _Run, work: Callable[[], None]) -> None:
        def guarded() -> None:
            try:
                if not run.cancel.is_set():
                    work()
            except TaskCancelledError:
                pass
            except Exception as exc:  # noqa: BLE001 — tout échec est montré, jamais laissé dans le fil
                if not run.cancel.is_set():
                    self._errored.emit(run, str(exc))

        self.executor.submit(guarded)

    def _render(self, run: _Run, plan: ListenPlan, view_ms: float, duration_ms: float) -> None:
        listening = run.prepared = prepare_listening(self._resolver, plan, run.key, view_ms, duration_ms,
                                                     cancel_event=run.cancel)
        key = tuple(excerpt_command(self._ffmpeg, listening, ""))
        path = self._excerpts.get(key)
        if path is None:
            path = self._work_dir / f"{uuid.uuid4().hex}.wav"
            try:
                render_excerpt(excerpt_command(self._ffmpeg, listening, path), cancel_event=run.cancel)
            except BaseException:
                path.unlink(missing_ok=True)
                raise
            self._excerpts[key] = path
            while len(self._excerpts) > _KEPT_EXCERPTS:
                self._excerpts.popitem(last=False)[1].unlink(missing_ok=True)
        self._excerpts.move_to_end(key)
        run.audio_path = str(path)
        if self._video_mode:
            path = self._render_video(run, plan, listening, path)
        self._rendered.emit(run, listening, str(path))

    def _render_video(self, run: _Run, plan: ListenPlan, listening: Listening, audio: Path) -> Path:
        """Extrait vidéo de la sortie avec l'audio de l'écoute (rendu une fois par fenêtre) ; vidéo absente ou en
        échec : l'audio seul, image noire et motif."""
        try:
            video = self._resolver.video(plan, cancel_cb=run.cancel.is_set)
        except RemuxError as exc:
            run.video_message = translate_text("Vidéo indisponible : {err}", err=str(exc))
            return audio
        if video is None:
            return audio
        run.display = video.display_size
        placed = excerpt_start(video, listening.start_ms, listening.duration_ms)
        if placed is None:
            return audio
        try:
            frame_s = self._resolver.video_frame_s(video, placed[0], cancel_cb=run.cancel.is_set)
        except RemuxError:
            frame_s = None  # image du départ introuvable : la recherche commence à l'instant demandé
        command = video_excerpt_command(self._ffmpeg, video, listening.start_ms, listening.duration_ms, "",
                                        audio=audio, frame_s=frame_s,
                                        tonemap=tonemap_filter(self._ffmpeg, video.hdr, cancel_cb=run.cancel.is_set))
        if command is None:
            return audio
        key = tuple(command)
        path = self._excerpts.get(key)
        if path is None:
            self._noted.emit(run, translate_text("Préparation de l'extrait vidéo…"))
            path = self._work_dir / f"{uuid.uuid4().hex}.mkv"
            try:
                render_excerpt([*command[:-1], str(path)], cancel_event=run.cancel)
            except RemuxError as exc:
                path.unlink(missing_ok=True)
                run.display, run.video_message = None, translate_text("Vidéo indisponible : {err}", err=str(exc))
                return audio
            except BaseException:
                path.unlink(missing_ok=True)
                raise
            self._excerpts[key] = path
            while len(self._excerpts) > _KEPT_EXCERPTS:
                self._excerpts.popitem(last=False)[1].unlink(missing_ok=True)
        self._excerpts.move_to_end(key)
        return path

    def _replace(self, run: _Run, plan: ListenPlan) -> None:
        if run.prepared is not None:
            run.prepared = refreshed(run.prepared, self._resolver, plan, run.key, cancel_event=run.cancel)
            self._replaced.emit(run, run.prepared)

    # ── Retours dans le fil de l'interface ─────────────────────────────────────────────────────────────────────
    def _on_rendered(self, run: _Run, listening: Listening, path: str) -> None:
        if run is not self._run:
            return
        run.listening = listening
        self._place_cues(listening)
        if self._video_mode:
            self.cue_screen.set_video(run.display, run.video_message)
            run.video_playing = path.endswith(".mkv")
            self.player.play(Path(path), video_sink=self._video_sink() if run.video_playing else None)
        else:
            self.player.play(Path(path))
        if run is not self._run:  # lecture refusée aussitôt
            return
        run.status = " • ".join(item for item in (self._status_text(listening), run.video_message) if item)
        self.status_changed.emit(run.status)
        self._on_position(0.0)

    def _on_replaced(self, run: _Run, listening: Listening) -> None:
        if run is self._run and run.listening is not None and sound_moved(run.listening, listening):
            self.stop()  # l'extrait rendu n'est plus celui de la sortie
            return
        if run is self._run:
            run.listening = listening
            self._place_cues(listening)
            status = self._status_text(listening)
            if status != run.status:  # synchro réglée pendant la lecture : refus apparu ou levé
                run.status = status
                self.status_changed.emit(status)

    def _status_text(self, listening: Listening) -> str:
        """Ligne d'état de l'extrait entendu (vide : rien à signaler, le bouton « Arrêter » dit déjà l'écoute)."""
        notes = []
        if listening.resumed:
            notes.append(translate_text("instant retiré de la sortie : écoute à la reprise"))
        if listening.draft:
            notes.append(translate_text("aperçu indicatif : la synchro ne sera pas appliquée telle quelle ({reason})",
                                        reason=listening.draft))
        if self.player.approximate:
            notes.append(translate_text("instant approximatif (lecture externe)"))
        text = " • ".join(notes)
        return text[:1].upper() + text[1:]

    def _on_noted(self, run: _Run, message: str) -> None:
        if run is self._run and run.listening is None:
            self.status_changed.emit(message)

    def _video_sink(self) -> QObject | None:
        """Récepteur des images de l'extrait (Qt Multimedia) ; ``None`` sans lui (son seul, image noire)."""
        if self._sink is None:
            try:
                from PySide6.QtMultimedia import QVideoSink
            except ImportError:
                return None
            sink = QVideoSink(self)
            sink.videoFrameChanged.connect(self._on_frame)
            self._sink = sink
        return self._sink

    def _on_frame(self, frame: object) -> None:
        if self._run is not None:
            self.cue_screen.set_frame(frame.toImage())  # type: ignore[attr-defined]

    def _on_errored(self, run: _Run, message: str) -> None:
        if run is self._run:
            self._fail(message)

    def _on_player_failed(self, message: str) -> None:
        run = self._run
        if run is not None and run.video_playing and run.audio_path:
            # Extrait vidéo refusé par le lecteur : écoute reprise sur l'audio, image noire et motif.
            run.video_playing = False
            run.video_message = translate_text("Vidéo illisible par le lecteur : {err}", err=message)
            self.cue_screen.set_frame(None)
            self.cue_screen.set_video(run.display, run.video_message)
            self.player.play(Path(run.audio_path))
            if run is not self._run:  # audio refusé aussitôt : échec déjà publié
                return
            listening = run.listening
            run.status = " • ".join(item for item in (self._status_text(listening) if listening else "",
                                                      run.video_message) if item)
            self.status_changed.emit(run.status)
            return
        if self.active:
            self._fail(message)

    def _fail(self, message: str) -> None:
        self.stop()
        self.status_changed.emit(translate_text("Erreur lors de la pré-écoute : {err}", err=message))
        self.failed.emit(message)

    def _place_cues(self, listening: Listening) -> None:
        self._shown = (listening.shown(listening.reference, self._cues[0]),
                       listening.shown(listening.target, self._cues[1]))
        self._show_screen(any(self._cues))

    def _show_screen(self, shown: bool) -> None:
        """Écran montré à la place cédée par le studio, jamais en plus d'elle : Qt agrandirait la fenêtre aussitôt."""
        if shown:
            self.screen_shown.emit(True)
            self.cue_screen.show()
        else:
            self.cue_screen.hide()
            self.screen_shown.emit(False)

    def _on_position(self, elapsed_ms: float) -> None:
        listening = self._run.listening if self._run is not None else None
        if listening is None:
            return
        self.playhead_changed.emit(listening.view_ms(elapsed_ms))
        self.cue_screen.show_cues(*([cue for start, stop, cue in shown if start <= elapsed_ms < stop]
                                for shown in self._shown))
