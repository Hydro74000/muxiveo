"""Écoute du Synchro Studio : pistes au choix, répliques et tête de lecture, réglages pendant la lecture, plans du
Conteneur et d'Hybrid (médias et lecteur simulés ; son comparé à la sortie : ``integration/test_listen_placement.py``)."""
from __future__ import annotations

import copy
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtCore import QObject, Signal

from core.config import AppConfig
from core.i18n import translate_text
from core.runner import TaskCancelledError
from core.subtitles.cues import SubtitleCue
from core.workflows.cadence import manual_cadence_choices
from core.workflows.listen_placement import ListenPlacement, ListenPlan, ListenResolver
from core.workflows.listen_session import (
    Listening,
    excerpt_command,
    listen_tracks,
    listening_moved,
    preferred_track,
    prepare_listening,
    sound_moved,
)
from core.workflows.remux_models import RemuxConfig, RemuxError, SourceInput, TrackEntry
from core.workflows.remux_sync_rewrite import SyncRewriteSettings
from core.workflows.sync_audio_window import WindowTrack
from core.workflows.sync_calibration import SyncCalibration, SyncSegment
from core.workflows.sync_ownership import is_linear
from ui.media_player import ExcerptPlayer
from ui.panels.remux_panel.models import ListenMemory
from ui.panels.remux_panel.widgets import sync_listen as listen_module
from ui.panels.remux_panel.widgets.sync_studio_dialog import SyncStudioDialog

_SILENCE = SyncCalibration((SyncSegment(0, 0), SyncSegment(60_000, 5_000)))
_CUT = SyncCalibration((SyncSegment(0, 0), SyncSegment(60_000, -5_000)))


def _qt_multimedia() -> bool:
    """Qt Multimedia chargeable (absent des machines de CI sans bibliothèques audio / vidéo système)."""
    try:
        from PySide6.QtMultimedia import QVideoSink  # noqa: F401
    except ImportError:
        return False
    return True


def _wait(app, predicate, timeout_s: float = 10.0) -> None:
    end = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < end:
        app.processEvents()
        time.sleep(0.002)
    assert predicate()


def _tracks(index: int, *kinds: tuple[str, str]) -> list[TrackEntry]:
    return [TrackEntry(number, kind, "EAC3" if kind == "audio" else "SRT", "5.1" if kind == "audio" else "", language,
                       "", entry_id=f"s{index}-{number}", file_id=f"src{index}",
                       orig_codec="eac3" if kind == "audio" else "subrip")
            for number, (kind, language) in enumerate(kinds)]


def _plan(**options) -> ListenPlan:
    """Master (VO audio, sous-titre) et donneur (VF audio, VO audio, sous-titre cible)."""
    sources = [SourceInput(Path("/films/master.mkv"), 0, _tracks(0, ("audio", "eng"), ("subtitle", "eng"))),
               SourceInput(Path("/films/donneur.mkv"), 1, _tracks(1, ("audio", "fra"), ("audio", "eng"), ("subtitle", "fra")))]
    order = [(0, 0, "s0-0"), (0, 1, "s0-1"), (1, 0, "s1-0"), (1, 2, "s1-2")]
    config = RemuxConfig(sources=sources, output=Path("/films/sortie.mkv"), track_order=order)
    return ListenPlan(config, **({"target": (1, "s1-2"), "reference": (0, "s0-1")} | options))


def _moved(plan: ListenPlan, key: tuple[int, str], calibration: SyncCalibration | int) -> ListenPlan:
    """Même plan, piste ``key`` à synchro propre."""
    value = SyncCalibration.linear(calibration) if isinstance(calibration, int) else calibration
    return replace(plan, config=replace(plan.config, sources=[replace(source, tracks=[
        replace(track, sync_calibration=value.to_dict(), sync_own="user", time_shift_ms=round(value.segments[0].shift_ms))
        if (source.file_index, track.entry_id) == key else track for track in source.tracks])
        for source in plan.config.sources]))


# ── Choix des pistes ────────────────────────────────────────────────────────────────────────────────────────────────
def test_tracks_are_listed_with_their_planned_sync() -> None:
    plan = _moved(_moved(_plan(follows=frozenset({(1, "s1-0")})), (1, "s1-0"), 120), (1, "s1-1"), _CUT)
    tracks = listen_tracks(plan)
    assert [item.key for item in tracks] == [(0, "s0-0"), (1, "s1-0"), (1, "s1-1")]  # sortie d'abord
    assert tracks[0].text == "master.mkv · #0 · eng · EAC3 5.1"
    assert tracks[1].badges == (translate_text("synchro prévue : {sync}", sync="+120 ms"), translate_text("suit cette synchro"))
    assert tracks[2].badges == (translate_text("piste non conservée"),
                                translate_text("synchro prévue : {sync}", sync=translate_text("1 coupure")))


def test_track_badges_name_the_studio_tracks_and_an_undecided_cadence() -> None:
    cadence = replace(SyncCalibration.linear(0), cadence_mismatch=manual_cadence_choices()[0], cadence_audio_method="auto",
                      cadence_method_auto=True)
    plan = _moved(_plan(target=(1, "s1-0"), reference=(0, "s0-0"), follows=frozenset({(1, "s1-0")})), (1, "s1-0"), cadence)
    reference, target, _other = listen_tracks(plan)
    assert reference.badges == (translate_text("Référence"),)
    assert target.badges == (translate_text("Cible"), translate_text("synchro prévue : {sync}", sync=translate_text("cadence")),
                             translate_text("méthode à trancher (écoute indicative en atempo)"))


def test_preselected_track() -> None:
    plan = _plan()
    tracks = listen_tracks(plan)
    assert preferred_track(plan, tracks, (1, "s1-1")) == (1, "s1-1")  # dernière écoutée pour cette cible
    assert preferred_track(plan, tracks, (4, "partie")) == (0, "s0-0")  # audio du fichier de la référence
    assert preferred_track(_plan(target=(1, "s1-1")), tracks) == (1, "s1-1")  # cible audio
    assert preferred_track(_plan(reference=None), tracks) == (1, "s1-0")  # langue de la cible
    assert preferred_track(plan, []) is None


# ── Extrait ─────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_playhead_waits_in_an_added_silence_and_jumps_over_a_cut() -> None:
    heard = Listening(ListenPlacement(SyncCalibration.linear(0)), 58_000, 15_000, ListenPlacement(_SILENCE))
    assert [heard.view_ms(at) for at in (0, 1_000, 3_000, 6_900, 8_000)] == [58_000, 59_000, 60_000, 60_000, 61_000]
    cut = Listening(ListenPlacement(SyncCalibration.linear(0)), 50_000, 15_000, ListenPlacement(_CUT))
    assert [cut.view_ms(at) for at in (9_000, 10_000, 11_000)] == [59_000, 65_000, 66_000]
    assert replace(heard, absolute=True).view_ms(3_000) == 61_000  # axe de sortie : elle avance dans le silence


def test_shown_cues_are_those_of_the_output() -> None:
    heard = Listening(ListenPlacement(SyncCalibration.linear(0)), 58_000, 10_000)
    cues = [SubtitleCue(57_000, 59_000, "avant"), SubtitleCue(59_500, 61_000, "à cheval"), SubtitleCue(70_000, 71_000, "après")]
    shown = heard.shown(ListenPlacement(_SILENCE), cues)
    assert [(start, stop, cue.text) for start, stop, cue in shown] == [
        (-1_000, 1_000, "avant"), (1_500, 2_000, "à cheval"), (7_000, 8_000, "à cheval")]
    assert heard.shown(None, cues) == []


class _Resolver:
    """Places données d'avance ; pistes demandées notées."""

    ffprobe = "ffprobe"

    def __init__(self, refused: str = "", **places: ListenPlacement) -> None:
        self.places = places
        self.refused = refused
        self.asked: list[str] = []

    def refusal(self, _plan: ListenPlan, *, cancel_cb=None) -> str:
        return self.refused

    def place(self, _plan: ListenPlan, key: tuple[int, str], *, cancel_cb=None) -> ListenPlacement:
        self.asked.append(key[1])
        return self.places.get(key[1].replace("-", "_"), ListenPlacement(SyncCalibration.linear(0)))


@pytest.fixture
def no_bluray_check(monkeypatch):
    monkeypatch.setattr("core.workflows.listen_session.require_bluray_opens", lambda *_a, **_k: None)


def test_excerpt_starts_where_the_reference_will_be(no_bluray_check) -> None:
    resolver = _Resolver(s0_1=ListenPlacement(_SILENCE), s1_2=ListenPlacement(SyncCalibration.linear(40), draft="refusée"))
    heard = prepare_listening(resolver, _plan(), (1, "s1-0"), 62_000, 15_000)
    assert (heard.start_ms, heard.resumed, heard.draft) == (67_000, False, "refusée")
    assert resolver.asked == ["s1-0", "s0-1", "s1-2"]
    # Instant coupé de la référence : reprise qui suit. Position absolue : axe de sortie, aucune conversion.
    head = ListenPlacement(SyncCalibration((SyncSegment(0, -2_000),)))
    resumed = prepare_listening(_Resolver(s0_1=head), _plan(), (1, "s1-0"), 500, 15_000)
    assert (resumed.start_ms, resumed.resumed) == (0, True)
    absolute = prepare_listening(_Resolver(s0_1=ListenPlacement(_SILENCE)), _plan(absolute=True), (1, "s1-0"), 62_000, 15_000)
    assert (absolute.start_ms, absolute.resumed) == (62_000, False)


def test_audio_target_shows_no_cue(no_bluray_check) -> None:
    resolver = _Resolver()
    heard = prepare_listening(resolver, _plan(target=(1, "s1-0"), reference=(0, "s0-0")), (1, "s1-0"), 0, 15_000)
    assert heard.target is None and resolver.asked == ["s1-0", "s0-0"]


def test_a_refused_track_not_heard_makes_the_excerpt_indicative(no_bluray_check) -> None:
    """Cible audio refusée au lancement pendant qu'on écoute la référence : la sortie ne sera pas celle de l'extrait."""
    heard = prepare_listening(_Resolver("coupures sans réécriture"), _plan(target=(1, "s1-0"), reference=(0, "s0-0")),
                              (0, "s0-0"), 0, 15_000)
    assert heard.draft == "coupures sans réécriture" and not heard.audio.draft
    placed = prepare_listening(_Resolver("autre", s1_0=ListenPlacement(_CUT, draft="la sienne")), _plan(), (1, "s1-0"),
                               0, 15_000)
    assert placed.draft == "la sienne"  # motif de la piste entendue d'abord


def test_only_the_sound_or_its_start_interrupts() -> None:
    plan = _plan()
    assert not listening_moved(plan, _moved(plan, (1, "s1-2"), 100), (1, "s1-0"))  # cible seule
    assert listening_moved(plan, _moved(plan, (1, "s1-0"), 100), (1, "s1-0"))
    assert listening_moved(plan, _moved(plan, (0, "s0-1"), 100), (1, "s1-0"))
    surer = replace(SyncCalibration.linear(100), confidence=0.5)  # même synchro, autre confiance
    assert not listening_moved(_moved(plan, (1, "s1-0"), 100), _moved(plan, (1, "s1-0"), surer), (1, "s1-0"))
    absolute = replace(plan, absolute=True)
    assert not listening_moved(absolute, _moved(absolute, (0, "s0-1"), 100), (1, "s1-0"))
    assert listening_moved(plan, replace(plan, config=replace(plan.config, sync_mode="physical")), (1, "s1-0"))


def test_refusal_judges_the_codecs_as_the_launch_reads_them(monkeypatch) -> None:
    """LPCM d'une playlist P7 lu en FLAC (D8) : coupures acceptées en physique, comme au lancement."""
    pcm = TrackEntry(1, "audio", "PCM", "", "fra", "", entry_id="s0-1", file_id="src0", orig_codec="pcm_bluray")
    config = RemuxConfig(sources=[SourceInput(Path("/films/disque.m2ts"), 0, [pcm])], output=Path("/films/sortie.mkv"),
                         track_order=[(0, 1, "s0-1")], sync_mode="physical", mux_backend="ffmpeg",
                         sync_calibrations={"0": _CUT.to_dict()})
    resolver = ListenResolver("ffmpeg", "ffprobe")
    assert "incompatible" in resolver.refusal(ListenPlan(config))  # lu tel quel : refusé
    monkeypatch.setattr("core.workflows.remux_bluray_dovi.readable_projection", lambda c: replace(c, sources=[
        replace(source, tracks=[replace(track, codec="FLAC", orig_codec="flac") for track in source.tracks])
        for source in c.sources]))
    assert resolver.refusal(ListenPlan(config)) == ""


def test_refusal_found_by_the_probe_of_a_track_not_heard(monkeypatch) -> None:
    """Refus que seule la sonde du lancement trouve (titre JOC d'origine) : annoncé, et sonde faite une fois."""
    asked: list[str] = []

    def decide(intent, **_kwargs):
        asked.append(intent.mapped_track.track.entry_id)
        if intent.mapped_track.track.entry_id == "s1-0":
            raise RemuxError("audio objet : calibration refusée")

    monkeypatch.setattr("core.workflows.listen_placement.decide_sync_rewrite", decide)
    moved = _moved(_plan(), (1, "s1-0"), _CUT)
    plan = replace(moved, config=replace(moved.config, mux_backend="ffmpeg"), settings=SyncRewriteSettings(enabled=True))
    resolver = ListenResolver("ffmpeg", "ffprobe")
    assert resolver.refusal(plan) == "audio objet : calibration refusée"
    assert resolver.refusal(plan) == "audio objet : calibration refusée" and asked == ["s1-0"]


def test_excerpt_command_is_the_windowed_render() -> None:
    track = WindowTrack(Path("/films/donneur.mkv"), 0, 48_000, 0.0)
    heard = Listening(ListenPlacement(_SILENCE, audio=track), 600_000, 30_000)
    command = excerpt_command("ffmpeg", heard, "/tmp/e.wav")
    assert command[-5:] == ["-ac", "2", "-c:a", "pcm_s16le", "/tmp/e.wav"]
    assert command.index("-ss") < command.index("-i")  # recherche en entrée, jamais un décodage depuis le début
    with pytest.raises(RemuxError):
        excerpt_command("ffmpeg", Listening(ListenPlacement(_SILENCE), 0, 1), "x")


# ── Bandeau d'écoute ────────────────────────────────────────────────────────────────────────────────────────────────
class _Player(QObject):
    position_changed = Signal(float)
    finished = Signal()
    failed = Signal(str)
    approximate = False

    def __init__(self, parent, _ffmpeg) -> None:
        super().__init__(parent)
        self.played: list[Path] = []
        self.sinks: list[object] = []
        self.playing = self.released = False

    def play(self, path: Path, video_sink=None) -> None:
        self.played.append(path)
        self.sinks.append(video_sink)
        self.playing = True

    def stop(self) -> None:
        self.playing = False

    def release(self) -> None:
        self.stop()
        self.released = True


class _Session:
    """Préparation et rendu simulés ; rendu retenu tant que ``gate`` n'est pas levé."""

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.gate.set()
        self.prepared: list[tuple[tuple[int, str], float, float]] = []
        self.refreshed = 0
        self.rendered: list[list[str]] = []
        self.cancelled = 0
        self.error = ""
        self.refused = ""
        self.audio: ListenPlacement | None = None
        self.placements: dict[str, ListenPlacement] = {}

    def prepare(self, _resolver, plan, key, view_ms, duration_ms, *, cancel_event):
        self.prepared.append((key, view_ms, duration_ms))
        track = WindowTrack(plan.track(key)[0], int(plan.track(key)[1].mkv_tid), 48_000, 0.0)
        return Listening(ListenPlacement(plan.position(key), audio=track), view_ms, duration_ms,
                         self.placements.get("reference", ListenPlacement(plan.position(plan.reference))),
                         ListenPlacement(plan.position(plan.target)))

    def refresh(self, listening, _resolver, plan, _key, *, cancel_event):
        self.refreshed += 1
        return replace(listening, audio=self.audio or listening.audio, target=ListenPlacement(plan.position(plan.target)),
                       refused=self.refused)

    def render(self, command, *, cancel_event):
        self.rendered.append(command)
        while not self.gate.wait(0.005):
            if cancel_event.is_set():
                self.cancelled += 1
                raise TaskCancelledError()
        if self.error:
            raise RemuxError(self.error)
        Path(command[-1]).write_bytes(b"RIFF")


@pytest.fixture
def session(monkeypatch):
    found = _Session()
    monkeypatch.setattr(listen_module, "prepare_listening", found.prepare)
    monkeypatch.setattr(listen_module, "refreshed", found.refresh)
    monkeypatch.setattr(listen_module, "render_excerpt", found.render)
    monkeypatch.setattr(listen_module, "ExcerptPlayer", _Player)
    return found


class _Bench:
    """Bandeau seul, plan remplaçable."""

    def __init__(self, tmp_path: Path, memory: ListenMemory | None = None) -> None:
        from PySide6.QtWidgets import QWidget

        self.host = QWidget()
        self.plan: ListenPlan | None = _plan()
        self.start_ms = 20_000.0
        self.listen = listen_module.SyncListen(self.host, ffmpeg="ffmpeg", ffprobe="ffprobe", work_dir=tmp_path,
                                               plan=lambda: self.plan, start_ms=lambda: self.start_ms, memory=memory)
        self.heads: list[float | None] = []
        self.texts: list[str] = []
        self.failures: list[str] = []
        self.listen.playhead_changed.connect(self.heads.append)
        self.listen.status_changed.connect(self.texts.append)
        self.listen.failed.connect(self.failures.append)
        self.listen.refresh()

    @property
    def playing(self) -> bool:
        return self.listen.player.playing


@pytest.fixture
def bench(qt_app, session, tmp_path):
    built: list[_Bench] = []

    def build(memory: ListenMemory | None = None) -> _Bench:
        built.append(_Bench(tmp_path, memory))
        return built[-1]

    yield build
    session.gate.set()
    for item in built:
        item.listen.close_session()
        item.listen.executor.shutdown(wait=True)
        item.host.deleteLater()
    qt_app.processEvents()


def test_listening_plays_the_chosen_track_from_the_shown_instant(qt_app, session, bench) -> None:
    panel = bench()
    assert panel.listen.track_combo.currentData() == (0, "s0-0") and panel.listen.button.isEnabled()
    panel.listen.set_cues([SubtitleCue(20_500, 22_000, "Hello", italic=True)], [SubtitleCue(21_000, 22_500, "Bonjour")])
    panel.listen.start()
    assert panel.listen.button.text() == translate_text("Arrêter")
    _wait(qt_app, lambda: panel.playing)
    assert session.prepared == [((0, "s0-0"), 20_000.0, 15_000.0)]
    assert not panel.listen.cue_screen.isHidden()
    for elapsed, texts in ((0, ("", "")), (700, ("Hello", "")), (1_500, ("Hello", "Bonjour")), (2_100, ("", "Bonjour")),
                           (3_000, ("", ""))):
        panel.listen.player.position_changed.emit(float(elapsed))
        assert panel.listen.cue_screen.texts == texts
    assert panel.heads[-1] == 23_000
    panel.listen.player.finished.emit()
    assert not panel.listen.active and panel.heads[-1] is None and panel.texts[-1] == ""
    assert panel.listen.cue_screen.isHidden() and panel.listen.button.text() == translate_text("Écouter")


def test_same_excerpt_is_rendered_once_and_old_ones_are_dropped(qt_app, session, bench, tmp_path) -> None:
    panel = bench()
    for start in (20_000, 20_000, 30_000, 40_000, 50_000, 60_000):
        panel.start_ms = start
        panel.listen.start()
        _wait(qt_app, lambda: panel.playing)
    assert len(session.rendered) == 5 and len(list(tmp_path.glob("*.wav"))) == 4
    assert panel.listen.player.played[0] == panel.listen.player.played[1]


def test_a_new_listening_replaces_the_one_being_prepared(qt_app, session, bench) -> None:
    session.gate.clear()
    panel = bench()
    panel.listen.start()
    _wait(qt_app, lambda: len(session.rendered) == 1)
    panel.start_ms = 90_000
    panel.listen.start()
    _wait(qt_app, lambda: session.cancelled == 1)
    session.gate.set()
    _wait(qt_app, lambda: panel.playing)
    assert len(panel.listen.player.played) == 1 and session.prepared[-1][1] == 90_000


def test_the_button_cancels_a_preparation(qt_app, session, bench, tmp_path) -> None:
    session.gate.clear()
    panel = bench()
    panel.listen.button.click()
    _wait(qt_app, lambda: len(session.rendered) == 1)
    panel.listen.button.click()
    _wait(qt_app, lambda: session.cancelled == 1)
    qt_app.processEvents()
    assert not panel.listen.active and not panel.listen.player.played and not panel.failures
    assert not list(tmp_path.glob("*.wav"))


def test_moving_the_sound_stops_moving_the_target_only_moves_its_cues(qt_app, session, bench) -> None:
    panel = bench()
    panel.listen.set_cues([], [SubtitleCue(21_000, 22_000, "Bonjour")])
    panel.listen.start()
    _wait(qt_app, lambda: panel.playing)
    panel.plan = _moved(_plan(), (1, "s1-2"), 2_000)
    panel.listen.plan_changed()
    _wait(qt_app, lambda: session.refreshed == 1)
    _wait(qt_app, lambda: bool(panel.listen._shown[1]) and panel.listen._shown[1][0][0] == 3_000)
    assert panel.playing and len(session.rendered) == 1
    panel.listen.player.position_changed.emit(3_500.0)
    assert panel.listen.cue_screen.texts == ("", "Bonjour")
    panel.plan = _moved(panel.plan, (0, "s0-0"), 40)
    panel.listen.plan_changed()
    _wait(qt_app, lambda: not panel.listen.active)
    assert not panel.playing


def test_a_sound_moved_by_another_track_stops_the_listening(qt_app, session, bench) -> None:
    """Piste voisine d'une source TS réglée : le son entendu change de place sans que sa propre synchro change."""
    panel = bench()
    panel.listen.start()
    _wait(qt_app, lambda: panel.playing)
    session.audio = ListenPlacement(SyncCalibration.linear(500))
    panel.plan = _moved(_plan(), (1, "s1-0"), 200)  # ni la piste entendue, ni la référence
    panel.listen.plan_changed()
    _wait(qt_app, lambda: not panel.listen.active)
    assert not panel.playing and session.refreshed == 1


def test_only_an_applied_change_of_the_sound_stops_the_listening() -> None:
    cuts = ListenPlacement(_CUT, audio=WindowTrack(Path("/films/donneur.mkv"), 0, 48_000, 0.0))
    heard = Listening(cuts, 0, 15_000, ListenPlacement(_SILENCE))
    surer = replace(heard, audio=replace(cuts, calibration=replace(_CUT, confidence=0.5)), refused="autre motif")
    assert not sound_moved(heard, surer)  # confiance d'une mesure : même rendu
    assert sound_moved(heard, replace(heard, audio=replace(cuts, calibration=_SILENCE)))
    assert sound_moved(heard, replace(heard, reference=ListenPlacement(_CUT)))
    assert not sound_moved(replace(heard, absolute=True), replace(heard, absolute=True, reference=ListenPlacement(_CUT)))


def test_a_target_moved_during_the_preparation_is_shown_at_its_new_place(qt_app, session, bench) -> None:
    session.gate.clear()
    panel = bench()
    panel.listen.set_cues([], [SubtitleCue(21_000, 22_000, "Bonjour")])
    panel.listen.start()
    _wait(qt_app, lambda: len(session.rendered) == 1)
    panel.plan = _moved(_plan(), (1, "s1-2"), 2_000)
    panel.listen.refresh()
    session.gate.set()
    _wait(qt_app, lambda: panel.playing and bool(panel.listen._shown[1]) and panel.listen._shown[1][0][0] == 3_000)


def test_a_track_gone_from_the_plan_stops_the_listening(qt_app, session, bench) -> None:
    panel = bench()
    panel.listen.start()
    _wait(qt_app, lambda: panel.playing)
    panel.plan = None
    panel.listen.refresh()
    assert not panel.listen.active and not panel.listen.button.isEnabled() and panel.listen.track_combo.count() == 0


def test_choices_are_remembered_for_the_session(qt_app, session, bench) -> None:
    memory = ListenMemory()
    panel = bench(memory)
    panel.listen.track_combo.setCurrentIndex(1)
    panel.listen.track_combo.activated.emit(1)
    panel.listen.duration_combo.setCurrentIndex(2)
    panel.listen.duration_combo.activated.emit(2)
    assert memory == ListenMemory({"s1-2": (1, "s1-0")}, 60)
    again = bench(memory)
    assert again.listen.track_combo.currentData() == (1, "s1-0") and again.listen.duration_combo.currentData() == 60
    again.plan = replace(_plan(), target=(0, "s0-1"), reference=None)
    again.listen.track_combo.clear()
    again.listen.refresh()
    assert again.listen.track_combo.currentData() == (0, "s0-0")  # autre cible : autre choix


def test_another_track_chosen_while_playing_is_heard_at_once(qt_app, session, bench) -> None:
    panel = bench()
    panel.listen.start()
    _wait(qt_app, lambda: panel.playing)
    panel.listen.track_combo.setCurrentIndex(1)
    panel.listen.track_combo.activated.emit(1)
    _wait(qt_app, lambda: len(panel.listen.player.played) == 2)
    assert session.prepared[-1][0] == (1, "s1-0")


def test_a_failed_render_is_reported_once(qt_app, session, bench) -> None:
    session.error = "Invalid data"
    panel = bench()
    panel.listen.start()
    _wait(qt_app, lambda: bool(panel.failures))
    assert panel.failures == ["Invalid data"] and not panel.listen.active
    assert panel.texts[-1] == translate_text("Erreur lors de la pré-écoute : {err}", err="Invalid data")


def test_a_refused_sync_and_a_removed_start_are_announced(qt_app, session, bench) -> None:
    session.placements["reference"] = ListenPlacement(SyncCalibration.linear(0), draft="réécriture désactivée")
    panel = bench()
    panel.listen.start()
    _wait(qt_app, lambda: panel.playing)
    assert "réécriture désactivée" in panel.texts[-1]


def test_a_refusal_appearing_or_lifted_while_playing_is_announced(qt_app, session, bench) -> None:
    panel = bench()
    panel.listen.start()
    _wait(qt_app, lambda: panel.playing)
    assert panel.texts[-1] == ""
    session.refused = "réécriture désactivée"
    panel.plan = _moved(_plan(), (1, "s1-2"), 2_000)
    panel.listen.plan_changed()
    _wait(qt_app, lambda: "réécriture désactivée" in panel.texts[-1])
    count = len(panel.texts)
    panel.plan = _moved(_plan(), (1, "s1-2"), 2_500)  # même refus : rien de nouveau à dire
    panel.listen.plan_changed()
    _wait(qt_app, lambda: session.refreshed == 2)
    qt_app.processEvents()
    assert len(panel.texts) == count
    session.refused = ""
    panel.plan = _moved(_plan(), (1, "s1-2"), 3_000)
    panel.listen.plan_changed()
    _wait(qt_app, lambda: len(panel.texts) > count and panel.texts[-1] == "")
    assert panel.playing


# ── Lecteur ─────────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.skipif(sys.platform == "win32", reason="script POSIX")
def test_external_player_is_followed_and_stopped(qt_app, tmp_path, monkeypatch) -> None:
    def missing(_parent):
        raise ImportError("QtMultimedia absent")

    monkeypatch.setattr("ui.media_player.create_media_player", missing)
    program = tmp_path / "ffplay"
    program.write_text("#!/bin/sh\nexec sleep 30\n")
    (tmp_path / "ffmpeg").write_text("#!/bin/sh\n")
    for file in (program, tmp_path / "ffmpeg"):
        file.chmod(0o755)
    host = QObject()
    player = ExcerptPlayer(host, str(tmp_path / "ffmpeg"))
    positions: list[float] = []
    ends: list[bool] = []
    player.position_changed.connect(positions.append)
    player.finished.connect(lambda: ends.append(True))
    player.play(tmp_path / "e.wav")
    process = player._process
    assert player.approximate and process is not None
    _wait(qt_app, lambda: len(positions) >= 2)
    assert positions[-1] > positions[0] >= 0
    player.stop()
    assert process.poll() is not None and not player.approximate and not ends
    program.write_text("#!/bin/sh\nexit 0\n")
    player.play(tmp_path / "e.wav")
    _wait(qt_app, lambda: ends == [True])
    # Arrêt en échec : motif de ffplay, sinon son code ; jamais une fin de lecture.
    failures: list[str] = []
    player.failed.connect(failures.append)
    program.write_text("#!/bin/sh\necho 'e.wav: Invalid data found when processing input' >&2\nexit 1\n")
    player.play(tmp_path / "e.wav")
    _wait(qt_app, lambda: len(failures) == 1)
    program.write_text("#!/bin/sh\nexit 3\n")
    player.play(tmp_path / "e.wav")
    _wait(qt_app, lambda: len(failures) == 2)
    assert failures == ["e.wav: Invalid data found when processing input",
                        translate_text("ffplay s'est arrêté (code {code}).", code=3)]
    assert ends == [True] and not player.approximate and player._stderr is None


def test_no_player_at_all_is_a_failure(qt_app, tmp_path, monkeypatch) -> None:
    def missing(_parent):
        raise ImportError("QtMultimedia absent")

    monkeypatch.setattr("ui.media_player.create_media_player", missing)
    monkeypatch.setattr("ui.media_player.shutil.which", lambda _name: None)
    host = QObject()
    player = ExcerptPlayer(host, str(tmp_path / "ffmpeg"))
    failures: list[str] = []
    player.failed.connect(failures.append)
    player.play(tmp_path / "e.wav")
    assert failures == [translate_text("Lecture impossible : ni Qt Multimedia ni ffplay.")] and not player.approximate


# ── Studio ──────────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def studio(qt_app, session, tmp_path, monkeypatch):
    monkeypatch.setattr(SyncStudioDialog, "_load_segment_audio_async", lambda *_a: None)
    opened: list[SyncStudioDialog] = []

    def build(*, plan: bool = True) -> SyncStudioDialog:
        entries = [TrackEntry(0, "audio", "EAC3", "", "fra", "", entry_id=name, file_id=name, orig_codec="eac3")
                   for name in ("ref", "tgt")]
        audio = TrackEntry(1, "audio", "EAC3", "", "fra", "", entry_id="son", file_id="ref", orig_codec="eac3")

        def read_plan(dialog: SyncStudioDialog) -> ListenPlan:
            shown = dialog.current_calibration
            target = replace(entries[1], sync_calibration=shown.to_dict(), sync_own="user")
            config = RemuxConfig([SourceInput(tmp_path / "ref.mkv", 0, [entries[0], audio]),
                                  SourceInput(tmp_path / "tgt.mkv", 1, [target])], tmp_path / "s.mkv", [])
            return ListenPlan(config, target=(1, "tgt"), reference=(0, "ref"))

        dialog = SyncStudioDialog(entries[1], tmp_path / "tgt.mkv", 0, entries[0], tmp_path / "ref.mkv", 0,
                                  listen_plan=read_plan if plan else None)
        opened.append(dialog)
        dialog.listen.refresh()
        return dialog

    yield build
    session.gate.set()
    for dialog in opened:
        dialog.close()
        _wait(qt_app, lambda dialog=dialog: dialog._shutdown.done.is_set())
    qt_app.processEvents()


def test_without_a_plan_the_studio_offers_no_listening(studio) -> None:
    assert studio(plan=False).listen.isHidden() and not studio().listen.isHidden()


def test_setting_the_heard_target_stops_the_listening(qt_app, studio) -> None:
    dialog = studio()
    assert dialog.listen.track_combo.currentData() == (1, "tgt")
    dialog.listen.start()
    _wait(qt_app, lambda: dialog.listen.player.playing)
    assert dialog.listen_status.isHidden() and dialog.axis.playhead_ms is not None
    dialog._step_shift(40)
    _wait(qt_app, lambda: not dialog.listen.active)
    assert dialog.listen_status.text() == "" and dialog.axis.playhead_ms is None


def test_setting_the_target_leaves_the_reference_playing(qt_app, studio) -> None:
    dialog = studio()
    combo = dialog.listen.track_combo
    combo.setCurrentIndex(next(row for row in range(combo.count()) if combo.itemData(row) == (0, "ref")))
    dialog.listen.start()
    _wait(qt_app, lambda: dialog.listen.player.playing)
    dialog._step_shift(40)
    dialog.listen.refresh()
    assert dialog.listen.active and dialog.axis.playhead_ms is not None
    dialog._goto_review_range(0)  # aucune zone : sans effet
    dialog.goto_edit.setText("00:05:00")
    dialog._goto_timestamp()  # navigation : lecture arrêtée
    assert not dialog.listen.active


def test_the_cue_screen_takes_the_place_of_the_tip(qt_app, studio) -> None:
    dialog = studio()
    dialog.listen.set_cues([], [SubtitleCue(0, 90_000, "Bonjour")])
    assert dialog.listen.cue_screen.isHidden() and not dialog.hint_lbl.isHidden()
    dialog.listen.start()
    _wait(qt_app, lambda: dialog.listen.player.playing)
    assert not dialog.listen.cue_screen.isHidden() and dialog.hint_lbl.isHidden()
    dialog.listen.stop()
    assert dialog.listen.cue_screen.isHidden() and not dialog.hint_lbl.isHidden()


def test_the_waveform_window_follows_the_playhead(qt_app, studio, monkeypatch) -> None:
    dialog = studio()
    windows: list[float] = []
    monkeypatch.setattr(dialog, "_load_segment_audio_async", lambda _idx, start_s, _cut: windows.append(start_s))
    dialog.axis.set_window(0, 20_000)
    for moment in (0.0, 19_000.0, 20_040.0, 20_080.0):
        dialog._on_playhead(moment)
    assert windows == [pytest.approx(19.04)]
    dialog.axis.set_window(19_040, 20_000)
    dialog._on_playhead(21_000.0)
    dialog.axis.set_window(300_000, 20_000)  # vue déplacée par l'utilisateur : gardée
    dialog._on_playhead(21_040.0)
    assert len(windows) == 1


def test_closing_the_studio_cancels_a_render(qt_app, session, studio) -> None:
    session.gate.clear()
    dialog = studio()
    dialog.listen.start()
    _wait(qt_app, lambda: len(session.rendered) == 1)
    folder = Path(dialog._temp_dir.name)
    dialog.close()
    _wait(qt_app, lambda: dialog._shutdown.done.is_set())
    assert session.cancelled == 1 and dialog.listen.player.released and not dialog.listen.player.played
    dialog.close()
    assert not folder.exists()


# ── Conteneur ───────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def films(qt_app, tmp_path):
    from tests.test_remux import _track
    from tests.test_remux_same_file_sync import _add_source
    from ui.panels.remux_panel import RemuxPanel

    panel = RemuxPanel(AppConfig())
    master = [_track(1, "audio", file_id="A"), _track(2, "subtitle", codec="SRT", file_id="A")]
    donor = [_track(1, "audio", file_id="B"), _track(2, "audio", file_id="B", language="eng"),
             _track(3, "subtitle", codec="SRT", file_id="B")]
    _add_source(panel, tmp_path, "A", master)
    _add_source(panel, tmp_path, "B", donor)
    yield panel, master, donor
    panel.close()


def _action(target: TrackEntry, reference: TrackEntry, calibration: SyncCalibration):
    from core.workflows.sync_ownership import StudioResult
    from core.workflows.sync_panel_state import studio_action

    scope = "subtitle" if target.is_subtitle else "audio"
    return studio_action(target.entry_id, StudioResult(calibration, "manual", scope), reference_id=reference.entry_id,
                         shown=SyncCalibration.linear(0))


def test_container_plan_is_what_the_validation_would_write(films) -> None:
    from ui.panels.remux_panel.functions.config_builder import current_config
    from ui.panels.remux_panel.functions.listen import listen_plan

    panel, (vo, vo_text), (vf, donor_vo, text) = films
    for target, reference, calibration in ((vf, vo, _CUT), (text, vo_text, SyncCalibration.linear(700)),
                                           (donor_vo, vf, SyncCalibration.linear(300))):
        before = copy.deepcopy([vars(track) for track in (vo, vo_text, vf, donor_vo, text)])
        action = _action(target, reference, calibration)
        logs: list[str] = []
        panel.log_message.connect(lambda _level, message: logs.append(message))
        plan = listen_plan(panel, action, target, reference)
        assert plan is not None and plan.target == (1, target.entry_id) and not logs  # sans fichier de sortie choisi
        assert before == [vars(track) for track in (vo, vo_text, vf, donor_vo, text)]  # aucune piste modifiée
        foreseen = {track.entry_id: plan.position((index, track.entry_id))
                    for index, tracks in enumerate(((vo, vo_text), (vf, donor_vo, text))) for track in tracks}
        panel._apply_sync_action(action)
        panel._output_edit.setText(str(plan.config.output))
        written = ListenPlan(current_config(panel))
        panel._output_edit.clear()
        assert foreseen == {track.entry_id: written.position((index, track.entry_id))
                            for index, tracks in enumerate(((vo, vo_text), (vf, donor_vo, text))) for track in tracks}


def test_container_plan_tells_which_tracks_follow(films) -> None:
    from ui.panels.remux_panel.functions.listen import listen_plan

    panel, (vo, vo_text), (vf, donor_vo, text) = films
    whole = listen_plan(panel, _action(vf, vo, SyncCalibration.linear(0)), vf, vo)
    assert whole.follows == {(1, vf.entry_id), (1, donor_vo.entry_id)}  # rien de réglé encore : elles suivraient
    alone = listen_plan(panel, _action(donor_vo, vf, SyncCalibration.linear(0)), donor_vo, vf)
    assert alone.follows == {(1, donor_vo.entry_id)}  # référence du même fichier : cible seule


def test_container_plan_uses_the_settings_of_the_remux(films) -> None:
    from ui.panels.remux_panel.functions.listen import listen_plan

    panel, (vo, _vo_text), (vf, *_rest) = films
    config = panel._config
    for name, value in (("sync_rewrite_enabled", False), ("sync_advanced_audio_rewrite_enabled", True),
                        ("aac_bitrate_per_channel_kbps", 128), ("eac3_bitrate_per_channel_kbps", 160)):
        setattr(config, name, value)
        plan = listen_plan(panel, _action(vf, vo, _CUT), vf, vo)
        assert plan.settings == panel._make_workflow().sync_rewrite_settings()


def test_container_studio_receives_its_plan(films, monkeypatch) -> None:
    panel, (vo, _vo_text), (vf, donor_vo, _text) = films
    monkeypatch.setattr(SyncStudioDialog, "_load_segment_audio_async", lambda *_a: None)
    sources = [panel._find_source(entry.file_id) for entry in (vf, vo)]
    dialog = panel._sync_studio_dialog(vf, sources[0], vo, sources[1], SyncCalibration.linear(0),
                                       action=lambda studio: _action(vf, vo, studio.current_calibration))
    try:
        dialog._step_shift(250)
        dialog.listen.refresh()
        texts = {dialog.listen.track_combo.itemData(row): dialog.listen.track_combo.itemText(row)
                 for row in range(dialog.listen.track_combo.count())}
        planned = translate_text("synchro prévue : {sync}", sync="+250 ms")
        assert planned in texts[(1, vf.entry_id)] and planned in texts[(1, donor_vo.entry_id)]
        assert translate_text("suit cette synchro") in texts[(1, donor_vo.entry_id)] and planned not in texts[(0, vo.entry_id)]
        assert dialog.listen._memory is panel._listen_memory and not vf.time_shift_ms
    finally:
        dialog.close()
        dialog._shutdown.done.wait(5)


# ── Hybrid ──────────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def hybrid(qt_app, tmp_path, monkeypatch):
    from tests.test_hybrid_sync_ui import _job, _select_job
    from ui.panels.hybrid_studio import HybridStudio

    monkeypatch.setattr(SyncStudioDialog, "_load_segment_audio_async", lambda *_a: None)
    monkeypatch.setattr(SyncStudioDialog, "_load_cues_async", lambda *_a: None)
    panel = HybridStudio(AppConfig())

    def select(master: SyncCalibration | None = None):
        config, calibration = _job(tmp_path)
        config.sync_mode = "container"
        if master is not None:
            track = config.sources[0].tracks[0]
            track.sync_calibration, track.sync_own = master.to_dict(), "user"
            track.time_shift_ms = round(master.segments[0].shift_ms)
        _select_job(panel, (config, calibration))
        return config, panel._sync_editor

    yield panel, select
    panel.close()
    _wait(qt_app, lambda: panel._shutdown.done.is_set())
    qt_app.processEvents()


def test_hybrid_plan_follows_each_edit_without_touching_the_episode(hybrid) -> None:
    _panel, select = hybrid
    config, editor = select()
    target, reference = config.sources[1].tracks[0], config.sources[0].tracks[0]
    editor._set_segment_shift(0, 500)
    plan = editor._listen_plan(editor)
    assert not plan.absolute and plan.reference == (0, reference.entry_id)
    assert plan.position((1, target.entry_id)).segments[0].shift_ms == 500
    assert plan.follows == {(1, config.sources[1].tracks[0].entry_id), (1, config.sources[1].tracks[1].entry_id)}
    assert plan.config is not config and plan.track((1, target.entry_id))[1] is not target
    assert {item.key[0] for item in listen_tracks(plan)} == {0, 1, 2}


def test_hybrid_absolute_studio_listens_on_the_output_axis(hybrid, no_bluray_check) -> None:
    """Master à silence ajouté : départ avant, dans et après le silence, sans conversion par la référence."""
    _panel, select = hybrid
    config, editor = select(_SILENCE)
    plan = editor._listen_plan(editor)
    reference = config.sources[0].tracks[0]
    assert plan.absolute and not is_linear(plan.position((0, reference.entry_id)))
    places = {"reference": ListenPlacement(_SILENCE)}
    resolver = _Resolver()
    resolver.place = lambda _plan, key, *, cancel_cb=None: (
        places["reference"] if key == plan.reference else ListenPlacement(_plan.position(key)))
    for view_ms in (55_000, 62_000, 66_000):
        heard = prepare_listening(resolver, plan, plan.reference, view_ms, 15_000)
        assert (heard.start_ms, heard.resumed) == (view_ms, False)
        assert [heard.view_ms(at) for at in (0, 7_000)] == [view_ms, view_ms + 7_000]
        cues = heard.shown(heard.reference, [SubtitleCue(59_000, 61_000, "Hello")])
        assert [(start + view_ms, stop + view_ms) for start, stop, _cue in cues] == [
            span for span in ((59_000, 60_000), (65_000, 66_000)) if span[1] > view_ms]


def test_hybrid_listen_button_toggles_the_shared_player(qt_app, session, hybrid) -> None:
    panel, select = hybrid
    warnings: list[str] = []
    panel.log_message.connect(lambda level, message: warnings.append(message) if level == "WARN" else None)
    _config, editor = select()
    editor.listen.refresh()
    panel.listen()
    _wait(qt_app, lambda: editor.listen.player.playing)
    panel.listen()
    assert not editor.listen.active
    session.error = "Invalid data"
    editor._current_start_s = 100.0  # autre extrait : le premier est gardé
    panel.listen()
    _wait(qt_app, lambda: not editor.listen.active)
    assert warnings == ["Invalid data"]


# ── Sous-titres image : extrait vidéo ───────────────────────────────────────────────────────────────────────────
def _image_cues() -> tuple[list[SubtitleCue], list[SubtitleCue]]:
    return ([SubtitleCue(20_500, 22_000, "", cue_id=("r", 0), image="a")],
            [SubtitleCue(20_600, 22_100, "", cue_id=("t", 0), image="b")])


def test_image_subtitles_play_a_video_excerpt_with_the_listening_audio(qt_app, session, bench, monkeypatch) -> None:
    from fractions import Fraction

    from core.workflows.listen_video import ListenVideo

    panel = bench()
    video = ListenVideo(Path("/films/master.mkv"), 0, ListenPlacement(SyncCalibration.linear(0)), 0.0, 0.0, 1920,
                        1080, Fraction(1), "pq")
    monkeypatch.setattr(ListenResolver, "video", lambda self, plan, cancel_cb=None: video)
    monkeypatch.setattr(ListenResolver, "video_frame_s", lambda self, video, raw_s, cancel_cb=None: None)
    monkeypatch.setattr(listen_module, "tonemap_filter", lambda _ffmpeg, kind, **_kwargs: f"tonemap-{kind}")
    panel.listen.set_cues(*_image_cues())
    assert panel.listen.cue_screen.video_mode and not panel.listen.side_combo.isHidden()
    panel.listen.start()
    _wait(qt_app, lambda: panel.playing)
    wav, mkv = session.rendered
    assert wav[-1].endswith(".wav") and mkv[-1].endswith(".mkv") and wav[-1] in mkv
    assert "libx264" in mkv and any(item.startswith("tonemap-pq") for item in mkv)
    # Sans Qt Multimedia : extrait vidéo lu par le son seul (image noire), sans récepteur d'images.
    assert panel.listen.player.played[-1].suffix == ".mkv"
    assert (panel.listen.player.sinks[-1] is not None) == _qt_multimedia()
    panel.listen.player.position_changed.emit(800.0)
    assert [cue.image for cue in panel.listen.cue_screen._cues[1]] == ["b"]  # état choisi par la position de lecture
    panel.listen.stop()
    panel.listen.start()  # même fenêtre : extraits audio et vidéo rendus une fois
    _wait(qt_app, lambda: panel.playing)
    assert len(session.rendered) == 2


def test_unavailable_video_keeps_the_audio_and_a_black_picture(qt_app, session, bench, monkeypatch) -> None:
    panel = bench()

    def unreadable(self, plan, cancel_cb=None):
        raise RemuxError("flux illisible")

    monkeypatch.setattr(ListenResolver, "video", unreadable)
    panel.listen.set_cues(*_image_cues())
    panel.listen.start()
    _wait(qt_app, lambda: panel.playing)
    assert panel.listen.player.played[-1].suffix == ".wav" and panel.listen.player.sinks[-1] is None
    message = translate_text("Vidéo indisponible : {err}", err="flux illisible")
    assert message in panel.texts[-1] and panel.listen.cue_screen._message == message


def test_a_video_excerpt_refused_by_the_player_falls_back_on_the_audio(qt_app, session, bench, monkeypatch) -> None:
    from fractions import Fraction

    from core.workflows.listen_video import ListenVideo

    panel = bench()
    video = ListenVideo(Path("/films/master.mkv"), 0, ListenPlacement(SyncCalibration.linear(0)), 0.0, 0.0, 1920,
                        1080, Fraction(1), "")
    monkeypatch.setattr(ListenResolver, "video", lambda self, plan, cancel_cb=None: video)
    monkeypatch.setattr(ListenResolver, "video_frame_s", lambda self, video, raw_s, cancel_cb=None: None)
    panel.listen.set_cues(*_image_cues())
    panel.listen.start()
    _wait(qt_app, lambda: panel.playing and panel.listen.player.played[-1].suffix == ".mkv")
    panel.listen.player.failed.emit("format non pris en charge")
    assert panel.listen.active and panel.listen.player.played[-1].suffix == ".wav"
    assert panel.listen.player.sinks[-1] is None and not panel.failures
    message = translate_text("Vidéo illisible par le lecteur : {err}", err="format non pris en charge")
    assert message in panel.texts[-1] and panel.listen.cue_screen._message == message
    panel.listen.player.failed.emit("sortie audio absente")  # échec de l'audio : écoute arrêtée
    assert not panel.listen.active and panel.failures == ["sortie audio absente"]


def test_image_tracks_switch_the_screen_to_video_before_their_images_are_read(qt_app, session, bench) -> None:
    panel = bench()
    panel.listen.set_image_tracks(True, reference=False)
    assert panel.listen.cue_screen.video_mode and panel.listen.side_combo.isHidden()
    panel.listen.set_image_tracks(True, reference=True)
    assert not panel.listen.side_combo.isHidden()


def test_an_audio_refused_at_once_after_the_fallback_keeps_its_own_failure(qt_app, session, bench, monkeypatch) -> None:
    from fractions import Fraction

    from core.workflows.listen_video import ListenVideo

    panel = bench()
    video = ListenVideo(Path("/films/master.mkv"), 0, ListenPlacement(SyncCalibration.linear(0)), 0.0, 0.0, 1920,
                        1080, Fraction(1), "")
    monkeypatch.setattr(ListenResolver, "video", lambda self, plan, cancel_cb=None: video)
    monkeypatch.setattr(ListenResolver, "video_frame_s", lambda self, video, raw_s, cancel_cb=None: None)
    panel.listen.set_cues(*_image_cues())
    panel.listen.start()
    _wait(qt_app, lambda: panel.playing and panel.listen.player.played[-1].suffix == ".mkv")
    player = panel.listen.player
    real_play = player.play

    def play(path, video_sink=None):
        real_play(path, video_sink)
        if Path(path).suffix == ".wav":
            player.failed.emit("sortie audio absente")  # échec synchrone de l'audio de repli

    player.play = play
    player.failed.emit("format non pris en charge")
    assert not panel.listen.active and panel.failures == ["sortie audio absente"]
    assert panel.texts[-1] == translate_text("Erreur lors de la pré-écoute : {err}", err="sortie audio absente")
