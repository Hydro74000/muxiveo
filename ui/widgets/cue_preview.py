"""Aperçu d'une réplique dans l'éditeur : image de la sortie prévue à son début, extrait de quelques secondes avec le
son ; répliques dessinées par-dessus (:class:`ui.widgets.cue_screen.CueScreen`), police et position indicatives."""
from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Any

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QCheckBox, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from core.i18n import translate_text
from core.runner import TaskCancelledError
from core.subtitles.cue_edits import CuePlan
from core.subtitles.cues import SubtitleCue
from core.workflows.cue_preview import UNPLACED, CuePicture, CuePreviewRenderer, Moment, shown_cues
from core.workflows.listen_placement import ListenPlan
from ui.design_system import colors as _C, font_px as _font_px, scale as _scale
from ui.media_player import ExcerptPlayer
from ui.panels.remux_panel.theme import _play_icon, _stop_icon
from ui.styles import _checkbox_style, _secondary_button
from ui.widgets.cue_screen import CueScreen

#: Réplique choisie ou modifiée : image demandée une fois le choix posé (ms).
_DELAY_MS = 250
_HEIGHT_PX = 220

#: Sortie prévue si ces répliques étaient validées ; ``None`` : piste absente de la sortie.
PlanReader = Callable[[CuePlan], "ListenPlan | None"]


@dataclass(eq=False)
class _Run:
    """Image ou extrait demandé ; ``excerpt`` : celui en lecture."""

    play: bool
    wanted: object
    cancel: threading.Event = field(default_factory=threading.Event)
    excerpt: CuePicture | None = None


class CuePreview(QWidget):
    """:meth:`open` : piste ouverte ; :meth:`show_cue` : réplique choisie et répliques prévues, à chaque changement."""

    _rendered = Signal(object, object)
    _errored = Signal(object, str)

    def __init__(self, parent: QWidget, executor: ThreadPoolExecutor) -> None:
        super().__init__(parent)
        self._executor = executor
        self._renderer: CuePreviewRenderer | None = None
        self._read_plan: PlanReader | None = None
        self._cue_plan = CuePlan()
        self._cues: tuple[SubtitleCue, ...] = ()
        self._shown: list[tuple[float, float, SubtitleCue]] = []  # pendant l'extrait
        self._moment: Moment | None = None
        self._chosen: object = None
        self._run: _Run | None = None
        self._still: CuePicture | None = None  # image de la réplique choisie
        self._still_of: object = None  # ce dont elle dépend (:meth:`_wanted`)
        self._sink: QObject | None = None
        self._build()
        self.player = ExcerptPlayer(self, "ffmpeg")
        self.player.position_changed.connect(self._on_position)
        self.player.finished.connect(self.stop)
        self.player.failed.connect(self._on_player_failed)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(_DELAY_MS)
        self._timer.timeout.connect(lambda: self._request(play=False))
        self._rendered.connect(self._on_rendered)
        self._errored.connect(self._on_errored)
        self.hide()

    def _build(self) -> None:
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(_scale(6))
        row = QHBoxLayout()
        self.enabled_box = QCheckBox(translate_text("Aperçu sur la vidéo"))
        self.enabled_box.setChecked(True)
        self.enabled_box.setStyleSheet(_checkbox_style())
        self.enabled_box.setToolTip(translate_text(
            "Aperçu indicatif : la police et la position des répliques dépendent du lecteur"))
        self.enabled_box.toggled.connect(self._on_enabled)
        row.addWidget(self.enabled_box)
        row.addStretch()
        self.button = _secondary_button(translate_text("Lire l'extrait"))
        self.button.setAutoDefault(False)
        self.button.setIcon(_play_icon())
        self.button.setToolTip(translate_text("Réplique et deux secondes de chaque côté, avec le son de la sortie"))
        self.button.clicked.connect(lambda: self.toggle())
        row.addWidget(self.button)
        column.addLayout(row)
        self.picture = CueScreen(self)
        self.picture.set_video_mode(True)
        self.picture.setFixedHeight(_scale(_HEIGHT_PX))
        self.picture.has_reference = False
        column.addWidget(self.picture)
        self._message = QLabel()
        self._message.setWordWrap(True)
        self._message.setStyleSheet(f"color:{_C.TEXT_SEC};font-size:{_font_px(11)}px;background:transparent;")
        self._message.hide()
        column.addWidget(self._message)

    # ── Piste et réplique ───────────────────────────────────────────────────────────────────────────────────────
    def open(self, plan: PlanReader | None, *, ffmpeg: str, ffprobe: str, images: object) -> None:
        """Piste ouverte ; ``plan`` absent : aucun aperçu. ``images`` : images des sous-titres PGS / VobSub."""
        self.close_track()
        self._read_plan = plan
        self.picture.images = images
        self.player.ffmpeg = ffmpeg
        if plan is not None:
            self._renderer = CuePreviewRenderer(ffmpeg, ffprobe)
        self.setVisible(plan is not None)

    def close_track(self) -> None:
        """Rendu et lecture arrêtés ; fichiers effacés hors du fil de l'interface."""
        self._drop_run()
        self._timer.stop()
        self.player.release()
        renderer, self._renderer = self._renderer, None
        self._read_plan = self._moment = self._still = self._chosen = None
        self._cues = ()
        self.picture.images = None
        self._draw_still()
        self._say("")
        if renderer is not None:
            try:
                self._executor.submit(renderer.close)
            except RuntimeError:  # exécuteur arrêté
                renderer.close()

    def show_cue(self, chosen: object, moment: Moment | None, plan: CuePlan, cues: Sequence[SubtitleCue]) -> None:
        """Réplique ``chosen`` (son identité) à ses bornes, parmi celles qu'écrira ``plan`` : texte et horaires suivis
        aussitôt, image redemandée une fois le réglage posé."""
        if self._read_plan is None:
            return
        if chosen != self._chosen:
            self._drop_run()
            self._still = None
            self._say("")
        self._chosen, self._moment, self._cue_plan = chosen, moment, plan
        self._cues = tuple(cues)
        self.button.setEnabled(moment is not None)
        run = self._run
        if run is not None and not run.play and run.wanted != self._wanted():
            self._drop_run()  # image d'un réglage abandonné
        if run is not None and run.play:
            if run.excerpt is not None:
                self._place_cues(run.excerpt)
            return
        self._draw_still()
        self._schedule()

    @property
    def _tick_ms(self) -> int:
        return self._moment.tick_ms if self._moment is not None else 1

    def _wanted(self) -> object:
        """Ce dont l'image dépend : bornes de la réplique et façon d'écrire la piste, jamais le texte."""
        return self._moment, self._cue_plan.converted, bool(self._cue_plan.edits)

    def _schedule(self) -> None:
        """Image demandée bientôt, si celle montrée n'est plus la bonne."""
        if self._moment is None or (self._still is not None and self._still_of == self._wanted()):
            self._timer.stop()
        else:
            self._timer.start()

    # ── Demandes ────────────────────────────────────────────────────────────────────────────────────────────────
    def toggle(self) -> None:
        """Lit l'extrait, ou l'arrête."""
        if self._run is not None and self._run.play:
            self.stop()
        else:
            self._request(play=True)

    def stop(self) -> None:
        """Extrait arrêté : image de la réplique, remise à jour si elle a changé pendant la lecture."""
        self._drop_run()
        self._draw_still()
        self._schedule()

    def _drop_run(self) -> None:
        run, self._run = self._run, None
        if run is not None:
            run.cancel.set()
            if run.play:
                self.player.stop()
        self._show_button()

    def _request(self, *, play: bool) -> None:
        self._timer.stop()
        moment, renderer = self._moment, self._renderer
        if moment is None or renderer is None or self._read_plan is None or not self.enabled_box.isChecked() or (
                not self.isVisible()):  # redemandée à l'affichage
            return
        self._drop_run()
        plan = self._read_plan(self._cue_plan)
        if plan is None:
            self._say(translate_text("Aperçu indisponible : cette piste n'est plus dans la sortie."))
            return
        run = self._run = _Run(play, self._wanted())
        self._show_button()
        if play:
            self._say(translate_text("Préparation de l'extrait…"))
        render = renderer.excerpt if play else renderer.still

        def work() -> None:
            signal: Any = self._rendered
            result: Any
            try:
                if run.cancel.is_set():
                    return
                result = render(plan, moment, run.cancel)
            except TaskCancelledError:
                return
            except Exception as exc:  # noqa: BLE001 — tout échec est montré, jamais laissé dans le fil
                signal, result = self._errored, str(exc)
            if run.cancel.is_set():
                return
            try:
                signal.emit(run, result)
            except RuntimeError:  # widget détruit pendant l'émission
                pass

        self._executor.submit(work)

    # ── Retours ─────────────────────────────────────────────────────────────────────────────────────────────────
    def _on_rendered(self, run: _Run, picture: CuePicture) -> None:
        if run is not self._run:
            return
        self._say(picture.notes)
        if not run.play:
            self._run, self._still, self._still_of = None, picture, run.wanted
            self._draw_still()
            return
        run.excerpt = picture
        self._place_cues(picture)
        self.picture.set_video(picture.display)
        self._play(picture)

    def _play(self, excerpt: CuePicture) -> None:
        assert excerpt.path is not None
        self.player.play(excerpt.path, video_sink=self._video_sink() if excerpt.video else None)
        self._on_position(0.0)

    def _on_errored(self, run: _Run, message: str) -> None:
        if run is self._run:
            self._drop_run()
            self._say(translate_text("Aperçu indisponible : {err}", err=translate_text(message)))

    def _on_player_failed(self, message: str) -> None:
        run = self._run
        excerpt = run.excerpt if run is not None else None
        if run is None or excerpt is None:
            return
        if excerpt.video:  # images refusées par le lecteur : son seul
            run.excerpt = replace(excerpt, path=excerpt.sound)
            self.picture.set_frame(None)
            self._say(translate_text("Vidéo illisible par le lecteur : {err}", err=message))
            self._play(run.excerpt)
            return
        self.stop()
        self._say(translate_text("Aperçu indisponible : {err}", err=message))

    def _on_position(self, elapsed_ms: float) -> None:
        if self._run is not None and self._run.excerpt is not None:
            self.picture.show_cues((), [cue for start, stop, cue in self._shown if start <= elapsed_ms < stop])

    def _video_sink(self) -> QObject | None:
        """Récepteur des images de l'extrait (Qt Multimedia) ; ``None`` sans lui : son seul."""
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
        if self._run is not None and self._run.excerpt is not None:
            self.picture.set_frame(frame.toImage())  # type: ignore[attr-defined]

    # ── Affichage ───────────────────────────────────────────────────────────────────────────────────────────────
    def _place_cues(self, excerpt: CuePicture) -> None:
        self._shown = shown_cues(excerpt.placement, self._cues, excerpt.start_ms, excerpt.start_ms + excerpt.duration_ms,
                                 self._tick_ms)

    def _draw_still(self) -> None:
        """Image de la réplique (noire en attendant) et répliques affichées à son début."""
        still, moment = self._still, self._moment
        self.picture.set_video(still.display if still is not None else None)
        if still is not None and still.path is not None:
            self.picture.set_frame(QImage(str(still.path)))
        if moment is None:
            self.picture.show_cues((), ())
            return
        placement = still.placement if still is not None else UNPLACED
        at_ms = moment.output(placement)[0]
        self.picture.show_cues((), [cue for low, high, cue in shown_cues(placement, self._cues, at_ms, at_ms + 1.0,
                                                                                self._tick_ms)
                                    if low <= 0 < high])

    def _say(self, message: str) -> None:
        self._message.setText(message)
        self._message.setVisible(bool(message) and self.enabled_box.isChecked())

    def _show_button(self) -> None:
        playing = self._run is not None and self._run.play
        self.button.setText(translate_text("Arrêter") if playing else translate_text("Lire l'extrait"))
        self.button.setIcon(_stop_icon() if playing else _play_icon())

    def _on_enabled(self, enabled: bool) -> None:
        self.picture.setVisible(enabled)
        self.button.setVisible(enabled)
        self._message.setVisible(enabled and bool(self._message.text()))
        if enabled:
            self.stop()  # image de la réplique demandée
        else:
            self._timer.stop()
            self._drop_run()

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        if self._run is None:
            self._schedule()

    def hideEvent(self, event: Any) -> None:
        """Page ou fenêtre quittée : lecture arrêtée."""
        super().hideEvent(event)
        if self._run is not None:
            self._drop_run()
            self._draw_still()


__all__ = ["CuePreview", "PlanReader"]
