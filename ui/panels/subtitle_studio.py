"""Page « Sous-titres Studio » : éditeur des répliques d'une piste du Conteneur (retouches validées sur la piste) ou
d'un fichier ouvert directement (répliques exportées dans un nouveau fichier)."""
from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QFrame, QHBoxLayout, QLabel, QMessageBox, QScrollArea, QVBoxLayout, QWidget,
)

from core.file_types import build_qt_filter, is_accepted
from core.i18n import translate_text
from core.inspector import FileInfo, FileInspector, SubtitleTrack
from core.lang_tags import Rfc5646LanguageTags, language_key
from core.ocr.native import conversion_unavailable, recognized_languages
from core.runner import TaskSignals
from core.subtitles.cue_edits import CueEdits, CuePlan
from core.subtitles.cues import subtitle_element_count
from core.subtitles.editor_source import EditorSource
from core.workflows.cue_preview import file_listen_plan
from core.workflows.listen_placement import ListenPlan
from core.workflows.sync_calibration import SyncCalibration
from core.workflows.sync_ownership import subtitle_kind
from ui.design_system import colors as C, font_px, scale
from ui.panels.hdr_studio.compare_tab import DropLineEdit
from ui.panels.remux_panel.models import CueEditRequest
from ui.shutdown import Shutdown, defer_close
from ui.styles import (
    _card, _checkbox_style, _combo_style, _input_style, _primary_button, _secondary_button, _section_label,
)
from ui.widgets.subtitle_editor import SubtitleEditor

_FORMATS = {"subrip": "SRT", "ass": "ASS", "ssa": "SSA", "webvtt": "WebVTT", "mov_text": "MP4",
            "hdmv_pgs_subtitle": "PGS", "dvd_subtitle": "VobSub"}

Export = Callable[[FileInfo, EditorSource, CuePlan, SyncCalibration | None], TaskSignals | None]


def _label(text: str = "", *, color: str | None = None, size: int = 11, bold: bool = False) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    label.setStyleSheet(f"color:{color or C.TEXT_SEC};font-size:{font_px(size)}px;font-weight:{700 if bold else 400};"
                        "background:transparent;")
    return label


def _track_title(track: SubtitleTrack) -> str:
    parts = (f"#{track.index}", _FORMATS.get(track.codec, track.codec), _language_name(track.language or ""), track.title or "",
             translate_text("Forcé") if track.forced else "")
    return " · ".join(filter(None, parts))


def _language_name(language: str) -> str:
    key = language_key(language)
    return (Rfc5646LanguageTags.iso639_2_name(key) or language) if key else ""


class SubtitleStudio(QWidget):
    """``lookup`` / ``apply`` : piste du Conteneur telle qu'elle est maintenant, répliques validées gardées sur elle ;
    ``export`` : répliques écrites dans un fichier choisi ; ``listen`` : sortie prévue de l'aperçu vidéo."""

    log_message = Signal(str, str)
    #: Répliques validées : retour au Conteneur.
    container_requested = Signal()
    _inspected = Signal(int, object, str)

    def __init__(self, config: Any, *, lookup: Callable[[str], CueEditRequest | None],
                 apply: Callable[[str, CuePlan], bool], export: Export,
                 listen: Callable[[str, CuePlan], ListenPlan | None] | None = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._config = config
        self._lookup, self._apply, self._export, self._listen = lookup, apply, export, listen
        self._file_plan: ListenPlan | None = None  # sortie d'un fichier ouvert directement (aperçu vidéo)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="subtitle-studio")
        self._token = 0
        self._info: FileInfo | None = None
        self._source: EditorSource | None = None
        self._request: CueEditRequest | None = None  # piste du Conteneur ; None : fichier ouvert directement
        self._opening = object()  # identité de l'ouverture en cours : celle d'un export lancé pour elle
        self._kept = CuePlan()  # répliques validées, exportées ou abandonnées : plus rien à demander
        self._building = False
        self.setAcceptDrops(True)
        self._build_ui()
        self._inspected.connect(self._on_inspected, Qt.ConnectionType.QueuedConnection)
        self._refresh()

    # ----- interface --------------------------------------------------------------------------------------------------

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, scale(24), 0, scale(20))
        outer.setSpacing(scale(12))
        # Défilement propre à la page : fenêtre basse ou étroite, rien n'est comprimé sous sa taille.
        scroll, content = QScrollArea(), QWidget()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setStyleSheet("QScrollArea{background:transparent;border:none;}")
        content.setObjectName("subtitleStudioBody")
        content.setStyleSheet("#subtitleStudioBody{background:transparent;}")
        body = QVBoxLayout(content)
        body.setContentsMargins(scale(28), 0, scale(28), 0)
        body.setSpacing(scale(12))
        body.addWidget(_label(translate_text("Sous-titres Studio"), color=C.TEXT_PRI, size=22, bold=True))
        body.addWidget(_label(translate_text(
            "Voir et retoucher les répliques telles qu'elles seront écrites : texte, horaires, découpage, "
            "reconnaissance du texte des sous-titres image.")))
        body.addWidget(self._build_source())
        self.editor = SubtitleEditor()
        self.editor.ready.connect(self._refresh)
        self.editor.failed.connect(self._on_failed)
        self.editor.changed.connect(self._refresh)
        body.addWidget(self.editor, 1)
        scroll.setWidget(content)
        outer.addWidget(scroll, 1)
        footer = QHBoxLayout()
        footer.setContentsMargins(scale(28), 0, scale(28), 0)
        footer.setSpacing(scale(8))
        self._export_button = _secondary_button(translate_text("Exporter…"))
        self._export_button.clicked.connect(lambda: self.export())
        footer.addWidget(self._export_button)
        footer.addStretch()
        self._discard_button = _secondary_button(translate_text("Ignorer les modifications"))
        self._discard_button.clicked.connect(self._discard)
        self._validate_button = _primary_button(translate_text("Valider"))
        self._validate_button.setToolTip(translate_text("Garder ces répliques sur la piste du Conteneur"))
        self._validate_button.clicked.connect(lambda: self.validate())
        footer.addWidget(self._discard_button)
        footer.addWidget(self._validate_button)
        outer.addLayout(footer)

    def _build_source(self) -> QWidget:
        card = _card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(scale(12), scale(10), scale(12), scale(10))
        layout.setSpacing(scale(8))
        layout.addWidget(_section_label(translate_text("SOURCE")))
        row = QHBoxLayout()
        row.setSpacing(scale(6))
        self._path_edit = DropLineEdit()
        self._path_edit.setPlaceholderText(translate_text(
            "Déposer une vidéo ou un fichier de sous-titres ici, ou choisir un fichier…"))
        self._path_edit.setStyleSheet(_input_style())
        self._path_edit.returnPressed.connect(self._load_typed)
        self._path_edit.dropped.connect(self.load_file)
        row.addWidget(self._path_edit, 1)
        browse = _secondary_button("…", fixed_width=32)
        browse.setToolTip(translate_text("Choisir un fichier"))
        browse.clicked.connect(self._browse)
        row.addWidget(browse)
        layout.addLayout(row)
        options = QHBoxLayout()
        options.setSpacing(scale(12))
        self._track_combo = self._combo()
        self._track_combo.activated.connect(self._on_track)
        options.addWidget(self._track_combo)
        self._convert_box = QCheckBox(translate_text("Convertir en texte (SRT) par OCR"))
        self._convert_box.setStyleSheet(_checkbox_style())
        self._convert_box.clicked.connect(self._reopen)
        options.addWidget(self._convert_box)
        self._language_combo = self._combo()
        self._language_combo.setToolTip(translate_text("Langue du texte à reconnaître"))
        self._language_combo.activated.connect(self._on_language)
        options.addWidget(self._language_combo)
        self._status = _label()
        options.addWidget(self._status, 1)
        layout.addLayout(options)
        return card

    @staticmethod
    def _combo() -> QComboBox:
        combo = QComboBox()
        combo.setStyleSheet(_combo_style())
        combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        return combo

    def _say(self, text: str, *, error: bool = False) -> None:
        self._status.setText(text)
        self._status.setStyleSheet(f"color:{C.ERROR if error else C.TEXT_SEC};font-size:{font_px(11)}px;"
                                   "background:transparent;")

    def _refresh(self) -> None:
        """Commandes selon la piste ouverte et ce qui reste à garder."""
        bound, source, plan = self._request is not None, self._source, self.editor.plan
        image = source is not None and source.image
        self._track_combo.setVisible(not bound and self._track_combo.count() > 0)
        self._convert_box.setVisible(image)
        self._language_combo.setVisible(image and not bound and self._language_combo.count() > 0)
        if source is not None and image:
            reason = conversion_unavailable(source.language, translate_text)
            self._convert_box.setChecked(plan.converted)
            self._convert_box.setEnabled(not reason or plan.converted)
            self._convert_box.setToolTip(translate_text("Indisponible : {reason}", reason=reason) if reason else "")
        self._export_button.setEnabled(self.editor.loaded)
        for button in (self._discard_button, self._validate_button):
            button.setVisible(bound)
        self._discard_button.setEnabled(self._request is not None and plan != self._request.plan)
        self._validate_button.setEnabled(self.editor.loaded and self._discard_button.isEnabled())

    # ----- ouverture --------------------------------------------------------------------------------------------------

    def open_request(self, request: CueEditRequest) -> bool:
        """Piste du Conteneur ouverte ; faux : l'utilisateur garde les répliques en cours."""
        if self._request is not None and self._request.entry_id == request.entry_id and (
                self.pending or (request == self._request and self.editor.loaded)):
            return True  # déjà à l'écran, retouches en cours comprises
        if not self.confirm_close():
            return False
        self._bind(request)
        return True

    def _bind(self, request: CueEditRequest) -> None:
        self._token += 1
        self._request, self._info = request, request.info
        self._path_edit.setText(str(request.source.path))
        self._track_combo.clear()
        self._say(translate_text("Piste #{idx} du Conteneur", idx=request.source.stream))
        self._open(request.source, request.plan)

    def _load_typed(self) -> None:
        text = self._path_edit.text().strip()
        if text:
            self.load_file(Path(text))

    def _browse(self) -> None:
        start = self._path_edit.text().strip() or str(Path.home())
        path, _ = QFileDialog.getOpenFileName(self, translate_text("Choisir un fichier"), start, build_qt_filter())
        if path:
            self.load_file(Path(path))

    def load_file(self, path: Path) -> None:
        """Fichier ouvert directement : pistes relevées en arrière-plan, la première est montrée."""
        path = Path(path)
        if not path.is_file() or not is_accepted(path):
            self._say(translate_text("Fichier introuvable ou non pris en charge : {name}", name=path.name), error=True)
            return
        if not self.confirm_close():
            self._path_edit.setText(str(self._source.path) if self._source is not None else "")
            return
        self._clear()
        self._path_edit.setText(str(path))
        self._say(translate_text("Inspection de {name}…", name=path.name))
        token, config = self._token, self._config
        ffprobe, mediainfo, ffmpeg = str(config.tool_ffprobe), str(config.tool_mediainfo), str(config.tool_ffmpeg)

        def task() -> None:
            try:
                info, error = FileInspector(ffprobe, mediainfo, ffmpeg_bin=ffmpeg).inspect(path), ""
            except Exception as exc:  # fichier illisible : motif montré à l'utilisateur
                info, error = None, str(exc) or exc.__class__.__name__
            try:
                self._inspected.emit(token, info, error)
            except RuntimeError:
                pass  # page détruite pendant l'inspection

        self._executor.submit(task)

    def _on_inspected(self, token: int, info: FileInfo | None, error: str) -> None:
        if token != self._token:
            return
        if info is None:
            self._say(translate_text("Fichier illisible : {error}", error=error), error=True)
            return
        tracks = [track for track in info.subtitle_tracks if subtitle_kind(track.codec) is not None]
        self._info = info
        for track in tracks:
            self._track_combo.addItem(_track_title(track), track)
        if not tracks:
            self._say(translate_text("Aucune piste de sous-titres modifiable dans {name}.", name=info.path.name),
                      error=True)
        else:
            self._open_track(tracks[0])
        self._refresh()

    def _open_track(self, track: SubtitleTrack) -> None:
        assert self._info is not None
        source = EditorSource(self._info.path, track.index, track.codec, track.language or "",
                              subtitle_element_count(self._info, track.index))
        self._language_combo.clear()
        if source.image:
            codes = recognized_languages()
            if codes and language_key(source.language) not in codes:
                self._language_combo.addItem(_language_name(source.language) or translate_text("Langue à choisir"),
                                             source.language)
            for name, code in sorted((_language_name(code) or code, code) for code in codes):
                self._language_combo.addItem(name, code)
            self._language_combo.setCurrentIndex(max(0, self._language_combo.findData(language_key(source.language))))
        self._say("")
        self._open(source, CuePlan())

    def _open(self, source: EditorSource, plan: CuePlan, *, at_ms: float | None = None) -> None:
        if at_ms is None:
            self._file_plan = None
            self._opening, self._kept = object(), plan
        self._source = source
        request = self._request
        placing: dict[str, Any] = ({"standalone": True} if request is None else
                                   {"calibration": request.calibration, "minimum_ms": request.minimum_ms})
        self.editor.open(source, plan, at_ms=at_ms, ffmpeg=str(self._config.tool_ffmpeg),
                         ffprobe=str(self._config.tool_ffprobe), preview=self._preview_plan, **placing)
        self._refresh()

    def _preview_plan(self, plan: CuePlan) -> ListenPlan | None:
        """Sortie du Conteneur si ``plan`` y était validé ; fichier ouvert directement : ce fichier."""
        if self._request is not None:
            return self._listen(self._request.entry_id, plan) if self._listen is not None else None
        if self._file_plan is None and self._info is not None and self._source is not None:
            self._file_plan = file_listen_plan(self._info, self._source.stream)
        return None if self._file_plan is None else self._file_plan.with_cues(plan)

    def _reopen(self, *_args: Any) -> None:
        """Conversion activée ou non, autre langue : piste relue, retouches gardées, même réplique à l'écran."""
        if self._source is None:
            return
        line = self.editor.current
        plan = replace(self.editor.plan, converted=self._convert_box.isChecked())
        self._open(self._source, plan, at_ms=line.row.cue.start_ms if line is not None else 0.0)

    def _on_track(self, index: int) -> None:
        track = self._track_combo.itemData(index)
        if track is None or (self._source is not None and track.index == self._source.stream):
            return
        if self.confirm_close():
            self._open_track(track)
        else:
            self._track_combo.setCurrentIndex(next(
                (row for row in range(self._track_combo.count())
                 if self._source is not None and self._track_combo.itemData(row).index == self._source.stream), 0))

    def _on_language(self, index: int) -> None:
        if self._source is None:
            return
        self._source = replace(self._source, language=str(self._language_combo.itemData(index) or ""))
        if self.editor.plan.converted:
            self._reopen()
        else:
            self._refresh()

    def _on_failed(self, message: str) -> None:
        self.log_message.emit("ERROR", message)
        self._refresh()

    def _clear(self) -> None:
        """Page vide ; l'inspection en cours est ignorée."""
        self._token += 1
        self._request = self._info = self._source = None
        self._opening, self._kept = object(), CuePlan()
        self._track_combo.clear()
        self._language_combo.clear()
        self._path_edit.clear()
        self._say("")
        self.editor.close_track()
        self._refresh()

    # ----- répliques gardées ------------------------------------------------------------------------------------------

    @property
    def pending(self) -> bool:
        """Des retouches ne sont ni validées, ni exportées, ni abandonnées."""
        plan = self.editor.plan
        if self._request is not None:
            return plan != self._kept
        return (plan.edits, plan.corrections) != (self._kept.edits, self._kept.corrections)

    def validate(self) -> bool:
        """Répliques gardées sur la piste du Conteneur, page du Conteneur demandée."""
        if self._request is None or not self.editor.loaded:
            return False
        if not self._keep_on_track():
            return False
        self.container_requested.emit()
        return True

    def _keep_on_track(self) -> bool:
        assert self._request is not None
        entry_id, plan = self._request.entry_id, self.editor.plan
        if not self._apply(entry_id, plan):
            self._say(translate_text("Cette piste n'est plus dans le Conteneur : les répliques peuvent encore être "
                                     "exportées."), error=True)
            return False
        self._kept = plan
        fresh = self._lookup(entry_id)
        if fresh is not None:
            self._request = fresh
        self._refresh()
        return True

    def _discard(self) -> None:
        if self._request is not None:
            self._bind(self._request)

    def export(self) -> bool:
        """Répliques écrites dans un fichier : horaires de la sortie pour une piste du Conteneur."""
        if self._info is None or self._source is None or not self.editor.loaded:
            return False
        plan, request, opening, image = self.editor.plan, self._request, self._opening, self._source.image
        signals = self._export(self._info, self._source, plan, None if request is None else request.calibration)
        if signals is None:
            return False
        if request is None:
            signals.connect_terminal(finished=lambda *_: self._on_exported(opening, plan, image))
        return True

    def _on_exported(self, opening: object, plan: CuePlan, image: bool) -> None:
        """Export terminé : ce que le fichier contient n'est plus à garder (piste image : ni texte, ni composition)."""
        if opening is not self._opening:
            return  # autre fichier ou autre piste ouverts depuis
        if image and not plan.converted:
            known = self._kept.edits.groups
            edits = CueEdits(tuple(group for group in plan.edits.groups if not group.composed or group in known))
            plan = CuePlan(edits, corrections=self._kept.corrections)
        self._kept = plan
        self._refresh()

    # ----- quitter la page, le fichier ou l'application ---------------------------------------------------------------

    def confirm_leave(self) -> bool:
        """Autre page demandée : les retouches d'un fichier ouvert directement restent à l'écran ; celles d'une piste du
        Conteneur sont validées ou abandonnées."""
        return self._request is None or self.confirm_close()

    def confirm_close(self) -> bool:
        """Vrai si rien ne reste à garder, ou si l'utilisateur vient de trancher."""
        if not self.pending:
            return True
        choice = self._ask()
        if choice == "keep":
            return self._keep_on_track()
        if choice == "drop":
            if self._request is not None:
                self._bind(self._request)
            else:
                self._kept = self.editor.plan
            return True
        return False

    def _ask(self) -> str:
        """« keep » (valider sur la piste), « drop » (abandonner) ou « stay »."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(translate_text("Répliques modifiées"))
        keep = None
        if self._request is not None:
            box.setText(translate_text("Les répliques modifiées ne sont pas encore validées sur la piste du Conteneur."))
            if self.editor.loaded:
                keep = box.addButton(translate_text("Valider"), QMessageBox.ButtonRole.AcceptRole)
        else:
            box.setText(translate_text("Les répliques modifiées n'ont pas été exportées."))
        drop = box.addButton(translate_text("Ignorer les modifications"), QMessageBox.ButtonRole.DestructiveRole)
        stay = box.addButton(translate_text("Rester sur la page"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(keep or stay)
        box.setEscapeButton(stay)
        box.exec()
        clicked = box.clickedButton()
        return "keep" if keep is not None and clicked is keep else "drop" if clicked is drop else "stay"

    def showEvent(self, event: Any) -> None:
        """Page remontrée : piste relue si le Conteneur l'a changée (synchro, conversion, langue) ou retirée."""
        super().showEvent(event)
        request = self._request
        if request is None or self.pending:
            return
        fresh = self._lookup(request.entry_id)
        if fresh is None:
            self._clear()
            self._say(translate_text("La piste ouverte n'est plus dans le Conteneur."))
        elif fresh != request:
            self._bind(fresh)

    def resizeEvent(self, event: Any) -> None:
        super().resizeEvent(event)
        self.editor.set_stacked(self.width() < scale(1000))

    def dragEnterEvent(self, event: Any) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: Any) -> None:
        for url in event.mimeData().urls():
            if url.isLocalFile():
                self.load_file(Path(url.toLocalFile()))
                break

    def closeEvent(self, event: Any) -> None:
        if not hasattr(self, "_shutdown"):
            self.setEnabled(False)
            self._token += 1
            self._shutdown = Shutdown(executors=(self._executor, self.editor.shutdown()))
        if defer_close(self, event, ready=self._shutdown.done.is_set()):
            return
        super().closeEvent(event)


__all__ = ["SubtitleStudio"]
