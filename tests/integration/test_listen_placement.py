"""Place des pistes à l'écoute du Synchro Studio : même son, mêmes répliques que la sortie réellement muxée."""
from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np
import pytest

from core.inspector import FileInspector
from core.matroska.reader import MatroskaReader
from core.subtitles.cues import read_subtitle_cues
from core.workflows.cadence import detect_cadence_from_metadata
from core.workflows.listen_placement import ListenPlacement, ListenPlan, ListenResolver
from core.workflows.listen_session import excerpt_command, prepare_listening, refreshed, render_excerpt, sound_moved
from core.workflows.remux import RemuxWorkflow
from core.workflows.remux_models import (
    RemuxConfig,
    RemuxValidationError,
    SourceInput,
    TrackEntry,
    tracks_from_file_info,
)
from core.workflows.sync_audio_window import window_audio_command
from core.workflows.sync_calibration import SyncCalibration, SyncSegment

from ._synth import wait_task

pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                       reason="ffmpeg/ffprobe requis"),
    pytest.mark.usefixtures("qt_app"),
]

_RATE = 48000
_CUTS = SyncCalibration((SyncSegment(0, 250), SyncSegment(3_000, -350), SyncSegment(6_000, 400)))
#: Salves de bruit (début, durée) irrégulières : un repère par seconde environ, aucun motif répété.
_BURSTS = "+".join(f"between(t,{at},{at + length})" for at, length in (
    (0.0, 0.13), (0.31, 0.2), (0.93, 0.4), (1.71, 0.11), (2.5, 0.6), (3.6, 0.2), (4.33, 0.5), (5.2, 0.3), (6.41, 0.45),
    (7.7, 0.2), (8.35, 0.5)))
_CUES = ((0.9, 2.0, "Bonjour"), (2.4, 3.4, "Comment vas-tu ?"), (4.1, 5.3, "Très bien"), (6.2, 7.5, "Au revoir"))


def _ffmpeg(*args: str) -> bytes:
    return subprocess.run(["ffmpeg", "-v", "error", "-y", "-nostdin", *args], check=True, capture_output=True,
                          timeout=120).stdout


def _stamp(seconds: float) -> str:
    return f"00:00:{int(seconds):02d},{round(seconds % 1 * 1000):03d}"


@dataclass(frozen=True)
class Donor:
    """Fichier donneur : conteneur, codec, retard propre de la piste audio, départ de tout le fichier."""

    suffix: str = ".mkv"
    codec: str = "eac3"
    audio_late_s: float = 0.0
    origin_s: float = 0.0
    subtitles: bool = True


def _media(path: Path, donor: Donor, *, video: bool, seed: int) -> Path:
    command: list[str] = []
    if video:
        command += ["-f", "lavfi", "-i", "color=s=64x64:r=25:d=9"]
    command += [*(["-itsoffset", str(donor.audio_late_s)] if donor.audio_late_s else []), "-f", "lavfi", "-i",
                f"anoisesrc=d=9:c=pink:r={_RATE}:a=0.5:seed={seed},volume='0.01+{_BURSTS}':eval=frame"]
    maps = ["-map", "0:v", "-map", "1:a"] if video else ["-map", "0:a"]
    if donor.subtitles:
        srt = path.with_suffix(".srt")
        srt.write_text("\n".join(f"{n}\n{_stamp(a)} --> {_stamp(b)}\n{text}\n"
                                 for n, (a, b, text) in enumerate(_CUES, 1)), encoding="utf-8")
        command += ["-i", str(srt)]
        maps += ["-map", f"{2 if video else 1}:s"]
    _ffmpeg(*command, *maps, "-ac", "2", "-c:v", "mpeg2video" if donor.suffix == ".ts" else "ffv1", "-c:a", donor.codec,
            "-strict", "-2", "-c:s", "srt", *(["-output_ts_offset", str(donor.origin_s)] if donor.origin_s else []),
            str(path))
    return path


def _config(tmp_path: Path, donor: Donor, *, backend: str, master: Donor = Donor(codec="ac3"), **options) -> RemuxConfig:
    paths = (_media(tmp_path / "master.mkv", master, video=True, seed=3),
             _media(tmp_path / f"donneur{donor.suffix}", donor, video=donor.suffix == ".ts", seed=7))
    sources, order = [], []
    for index, path in enumerate(paths):
        tracks = tracks_from_file_info(FileInspector().inspect(path), file_id=f"src-{index}")
        sources.append(SourceInput(path, index, tracks))
        order += [(index, track.mkv_tid, track.entry_id) for track in tracks if not index or track.track_type != "video"]
    return RemuxConfig(sources=sources, output=tmp_path / "sortie.mkv", track_order=order, keep_chapters=False,
                       mux_backend=backend, work_dir=tmp_path / "work", **options)


def _shift_donor(config: RemuxConfig, offset_ms: int) -> RemuxConfig:
    master, donor = config.sources
    return replace(config, sources=[master, replace(donor, tracks=[
        replace(track, time_shift_ms=offset_ms) if track.track_type in {"audio", "subtitle"} else track
        for track in donor.tracks])])


def _workflow(**options: bool) -> RemuxWorkflow:
    return RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe",
                         **({"sync_rewrite_enabled": True, "sync_advanced_audio_rewrite_enabled": True} | options))


def _pcm(*args: str) -> np.ndarray:
    return np.frombuffer(_ffmpeg(*args, "-ac", "1", "-ar", str(_RATE), "-f", "f32le", "-"), dtype="<f4")


def _lag(reference: np.ndarray, heard: np.ndarray, reach: int = _RATE // 2) -> tuple[int, float]:
    """Retard (échantillons) de ``heard`` sur ``reference`` et part du son retrouvée à cet écart."""
    size = 1 << (2 * len(reference)).bit_length()
    a, b = reference - reference.mean(), heard - heard.mean()
    product = np.fft.irfft(np.fft.rfft(b, size) * np.conj(np.fft.rfft(a, size)), size)
    lags = np.r_[0:reach, -reach:0]
    best = int(lags[int(np.argmax(product[lags]))])
    return best, float(product[best] / max(1e-9, np.linalg.norm(a) * np.linalg.norm(b)))


def _assert_heard(placement: ListenPlacement, output: Path, position: int, lead_ms: float | None) -> float:
    """Fenêtres de l'écoute = tranches de la piste ``position`` (audio) de la sortie, à 1 ms près. ``lead_ms`` : retard de
    toute la sortie (``avoid_negative_ts`` de FFmpeg, pré-roll d'une piste copiée), relevé sur la première piste."""
    assert placement.audio is not None
    whole = _pcm("-copyts", "-i", str(output), "-map", f"0:a:{position}", "-af", "aresample=async=1:first_pts=0")
    whole = np.concatenate([whole, np.zeros(_RATE * 6, dtype="<f4")])
    for start_ms in (0, 2_300, 4_800):
        heard = np.frombuffer(subprocess.run(
            window_audio_command("ffmpeg", placement.audio, placement.calibration, start_ms, 3_500,
                                 crossfade_ms=placement.crossfade_ms, output_args=["-ac", "1", "-f", "f32le", "-"]),
            check=True, capture_output=True, timeout=60).stdout, dtype="<f4")
        wanted = whole[start_ms * _RATE // 1000:][:len(heard)]
        lag, found = _lag(wanted, heard)
        late_ms = -lag * 1000 / _RATE
        if lead_ms is None:
            lead_ms = late_ms if late_ms > 1 else 0.0
        assert abs(late_ms - lead_ms) <= 1 and lead_ms < 25 and found > 0.9, (start_ms, late_ms, lead_ms, found)
    assert lead_ms is not None
    return lead_ms


def _shown_in_output(output: Path, position: int) -> list[tuple[float, float]]:
    reader = MatroskaReader(output)
    track = [track for track in reader.tracks() if track.track_type == 17][position]
    shown = []
    for block in reader.blocks(track_numbers={track.number}):
        start = block.timestamp_ms
        stop = start + (block.duration_ms or 0)
        if stop > 0:
            shown.append((max(0, start), stop))
    return shown


def _assert_read(placement: ListenPlacement, path: Path, track: TrackEntry, output: Path, position: int,
                 lead_ms: float) -> None:
    """Répliques de l'écran = blocs de la piste ``position`` (sous-titres) de la sortie, à 2 ms près."""
    cues = read_subtitle_cues(path, int(track.mkv_tid), ffmpeg="ffmpeg", ffprobe="ffprobe").cues
    shown = [piece for cue in cues for piece in placement.shown(cue.start_ms, cue.end_ms)]
    wanted = _shown_in_output(output, position)
    assert len(shown) == len(wanted) and np.abs(np.array(shown) + lead_ms - np.array(wanted)).max() <= 2, (shown, wanted)


def _check(config: RemuxConfig, **settings: bool) -> dict[tuple[int, str], ListenPlacement]:
    """Sortie muxée pour de bon, puis place de chaque piste audio et sous-titre comparée à ce qu'elle contient."""
    workflow = _workflow(**settings)
    plan = ListenPlan(config, workflow.sync_rewrite_settings())
    resolver = ListenResolver("ffmpeg", "ffprobe")
    state = wait_task(workflow.run(config), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    counts = {"audio": 0, "subtitle": 0}
    placements = {}
    lead_ms = None
    for source_index, _stream, entry_id in config.track_order:
        path, track = plan.track((source_index, entry_id))
        if track.track_type not in counts:
            continue
        placement = placements[(source_index, track.track_type)] = resolver.place(plan, (source_index, entry_id))
        assert not placement.draft
        if track.track_type == "audio":
            lead_ms = _assert_heard(placement, config.output, counts["audio"], lead_ms)
        else:
            _assert_read(placement, path, track, config.output, counts["subtitle"], lead_ms or 0.0)
        counts[track.track_type] += 1
    return placements


_BACKENDS = pytest.mark.parametrize("backend", ["native", "ffmpeg"])


@_BACKENDS
@pytest.mark.parametrize("donor", [Donor(audio_late_s=0.5), Donor(origin_s=0.5), Donor(suffix=".ts", subtitles=False),
                                   Donor(suffix=".mp4", codec="aac", subtitles=False)],
                         ids=["audio à +500 ms", "fichier à +500 ms", "ts", "mp4"])
@pytest.mark.parametrize("offset_ms", [0, 700, -400])
def test_donor_is_heard_where_the_output_places_it(tmp_path: Path, backend: str, donor: Donor, offset_ms: int) -> None:
    _check(_shift_donor(_config(tmp_path, donor, backend=backend), offset_ms))


@_BACKENDS
@pytest.mark.parametrize("master", [Donor(codec="ac3", origin_s=0.5), Donor(codec="ac3", audio_late_s=0.5)],
                         ids=["fichier à +500 ms", "audio à +500 ms"])
def test_late_reference_is_heard_and_read_where_the_output_places_it(tmp_path: Path, backend: str,
                                                                    master: Donor) -> None:
    placements = _check(_config(tmp_path, Donor(), backend=backend, master=master))
    reference = placements[(0, "audio")]
    # Tête de lecture : l'instant de sortie entendu revient à l'instant de la référence affiché par le studio.
    assert reference.output_ms(1_500) == (1_500, True) and reference.view_ms(1_500) == 1_500


@_BACKENDS
@pytest.mark.parametrize("mode", ["container", "physical"])
@pytest.mark.parametrize("calibration", [
    _CUTS,
    replace(_CUTS, cadence_mismatch=detect_cadence_from_metadata(24000 / 1001, 25.0), cadence_audio_method="asetrate"),
], ids=["coupes", "coupes et cadence"])
def test_recut_donor_is_heard_where_the_output_places_it(tmp_path: Path, backend: str, mode: str,
                                                        calibration: SyncCalibration) -> None:
    config = _config(tmp_path, Donor(origin_s=0.5), backend=backend, sync_mode=mode,
                     sync_calibrations={"1": calibration.to_dict()})
    placements = _check(config)
    audio = placements[(1, "audio")]
    assert audio.calibration.cuts_count == 2 and audio.crossfade_ms == config.crossfade_ms


@_BACKENDS
@pytest.mark.parametrize("advanced", [True, False], ids=["copie avec coupe", "décalage conteneur"])
@pytest.mark.parametrize("offset_ms", [-1_007, 305])
def test_copied_dts_is_heard_from_its_first_kept_packet(tmp_path: Path, backend: str, advanced: bool,
                                                       offset_ms: int) -> None:
    """DTS avancé : coupe aux paquets remise à zéro (FFmpeg), paquet à cheval sur zéro retiré (natif, décalage
    conteneur) ; réplique de 0,9 à 2 s affichée dès le départ de la sortie."""
    config = _shift_donor(_config(tmp_path, Donor(codec="dca"), backend=backend), offset_ms)
    placements = _check(config, sync_advanced_audio_rewrite_enabled=advanced)
    audio = placements[(1, "audio")].calibration
    assert (audio.cuts_count == 1) is (offset_ms < 0)


@_BACKENDS
def test_offset_mode_and_unkept_track_follow_the_container_route(tmp_path: Path, backend: str) -> None:
    """Piste en mode « offset » : copiée, jamais réécrite ; piste non conservée : place qu'elle prendrait."""
    config = _shift_donor(_config(tmp_path, Donor(), backend=backend), -1_007)
    master, donor = config.sources
    config = replace(config, sources=[master, replace(donor, tracks=[
        replace(track, sync_rewrite_mode="offset") for track in donor.tracks])])
    placements = _check(config)
    key = next((1, track.entry_id) for track in donor.tracks if track.track_type == "audio")
    dropped = ListenPlan(replace(config, track_order=[item for item in config.track_order if item[2] != key[1]]),
                         _workflow().sync_rewrite_settings())
    assert not dropped.retained(key)
    assert ListenResolver("ffmpeg", "ffprobe").place(dropped, key) == placements[(1, "audio")]


def test_refused_sync_is_a_draft(tmp_path: Path) -> None:
    """Synchro à coupes sans réécriture : refusée au lancement, écoute indicative depuis sa calibration."""
    config = _config(tmp_path, Donor(audio_late_s=0.5), backend="native", sync_calibrations={"1": _CUTS.to_dict()})
    workflow = _workflow(sync_rewrite_enabled=False)
    with pytest.raises(RemuxValidationError, match="réécriture sync"):
        workflow.run(config)
    plan = ListenPlan(config, workflow.sync_rewrite_settings())
    key = next((1, track.entry_id) for track in config.sources[1].tracks if track.track_type == "audio")
    placement = ListenResolver("ffmpeg", "ffprobe").place(plan, key)
    assert "réécriture sync" in placement.draft and placement.calibration == _CUTS and placement.audio is not None


@_BACKENDS
@pytest.mark.parametrize("audio_late", [False, True], ids=["fichier à +500 ms", "audio à +500 ms"])
def test_an_excerpt_is_a_slice_of_the_output(tmp_path: Path, backend: str, audio_late: bool) -> None:
    """Écoute complète (départ, rendu, répliques, tête) du donneur à coupes face au sous-titre d'un master tardif."""
    master = Donor(codec="ac3", **({"audio_late_s": 0.5} if audio_late else {"origin_s": 0.5}))
    config = _config(tmp_path, Donor(origin_s=0.5), backend=backend, master=master,
                     sync_calibrations={"1": _CUTS.to_dict()})
    workflow = _workflow()
    state = wait_task(workflow.run(config), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    keys = {(source.file_index, track.track_type): (source.file_index, track.entry_id)
            for source in config.sources for track in source.tracks}
    plan = ListenPlan(config, workflow.sync_rewrite_settings(), target=keys[(1, "subtitle")], reference=keys[(0, "subtitle")])
    resolver = ListenResolver("ffmpeg", "ffprobe")
    for view_ms in (500, 2_600, 5_000):
        heard = prepare_listening(resolver, plan, keys[(1, "audio")], view_ms, 3_500)
        assert not heard.draft and not heard.resumed and heard.view_ms(0) == pytest.approx(view_ms, abs=1)
        excerpt = tmp_path / "extrait.wav"
        render_excerpt(excerpt_command("ffmpeg", heard, excerpt))
        whole = _pcm("-copyts", "-i", str(config.output), "-map", "0:a:1", "-af", "aresample=async=1:first_pts=0")
        whole = np.concatenate([whole, np.zeros(_RATE * 6, dtype="<f4")])
        sound = _pcm("-i", str(excerpt))
        assert len(sound) == pytest.approx(3.5 * _RATE, abs=2)
        lag, found = _lag(whole[round(heard.start_ms * _RATE / 1000):][:len(sound)], sound)
        lead_ms = -lag * 1000 / _RATE
        assert -1 <= lead_ms < 25 and found > 0.9, (view_ms, lead_ms, found)
        for position, (place, source) in enumerate(((heard.reference, 0), (heard.target, 1))):
            path, track = plan.track(keys[(source, "subtitle")])
            cues = read_subtitle_cues(path, int(track.mkv_tid), ffmpeg="ffmpeg", ffprobe="ffprobe").cues
            shown = [(start, stop) for start, stop, _cue in heard.shown(place, cues)]
            begin, end = heard.start_ms, heard.start_ms + 3_500
            wanted = [(start - lead_ms - begin, stop - lead_ms - begin)
                      for start, stop in _shown_in_output(config.output, position)
                      if stop - lead_ms > begin + 2 and start - lead_ms < end - 2]
            shown = [(start, stop) for start, stop in shown if stop > 2 and start < 3_498]
            assert len(shown) == len(wanted) and np.abs(np.array(shown) - np.array(wanted)).max(initial=0) <= 3, (
                view_ms, position, shown, wanted)


def _two_audio_ts(path: Path) -> Path:
    """TS dont la seconde piste audio commence 500 ms après la première."""
    noise = "anoisesrc=d=9:c=pink:r=" + str(_RATE) + ":a=0.5:seed={},volume='0.01+" + _BURSTS + "':eval=frame"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=9", "-f", "lavfi", "-i", noise.format(7),
            "-itsoffset", "0.5", "-f", "lavfi", "-i", noise.format(11),
            "-map", "0:v", "-map", "1:a", "-map", "2:a", "-ac", "2", "-c:v", "mpeg2video", "-c:a", "eac3", str(path))
    return path


@_BACKENDS
@pytest.mark.parametrize("mode", ["physical", "container"])
def test_ts_sibling_keeps_its_place_when_the_other_track_is_read_apart(tmp_path: Path, backend: str, mode: str) -> None:
    """TS : première piste audio préparée (physique, +200 ms) ou réécrite (conteneur, avancée de 400 ms), lue hors de
    l'entrée de sa source ; la seconde, commencée 500 ms plus tard, garde sa place (origine des flux encore lus)."""
    paths = (_media(tmp_path / "master.mkv", Donor(codec="ac3"), video=True, seed=3), _two_audio_ts(tmp_path / "d.ts"))
    sources, order = [], []
    for index, path in enumerate(paths):
        tracks = tracks_from_file_info(FileInspector().inspect(path), file_id=f"src-{index}")
        if index:
            first = next(rank for rank, track in enumerate(tracks) if track.track_type == "audio")
            tracks[first] = replace(tracks[first], time_shift_ms=200 if mode == "physical" else -400)
        sources.append(SourceInput(path, index, tracks))
        order += [(index, track.mkv_tid, track.entry_id) for track in tracks if not index or track.track_type != "video"]
    config = RemuxConfig(sources=sources, output=tmp_path / "sortie.mkv", track_order=order, keep_chapters=False,
                         mux_backend=backend, work_dir=tmp_path / "work", sync_mode=mode)
    placed = _check(config)
    if mode == "physical":
        # Première réglée pendant l'écoute de la seconde : le son de la seconde change de place, l'écoute s'arrête.
        settings = _workflow().sync_rewrite_settings()
        donor = sources[1]
        second = [(1, track.entry_id) for track in donor.tracks if track.track_type == "audio"][1]
        before = ListenPlan(replace(config, sources=[sources[0], replace(donor, tracks=[
            replace(track, time_shift_ms=0) for track in donor.tracks])]), settings)
        resolver = ListenResolver("ffmpeg", "ffprobe")
        heard = prepare_listening(resolver, before, second, 500, 3_000)
        after = refreshed(heard, resolver, ListenPlan(config, settings), second)
        assert sound_moved(heard, after) and after.audio == placed[(1, "audio")]


@_BACKENDS
@pytest.mark.parametrize("settings", [{}, {"sync_advanced_audio_rewrite_enabled": False}, {"sync_rewrite_enabled": False}],
                         ids=["réécriture avancée", "réécriture simple", "sans réécriture"])
def test_reencoded_variant_moved_earlier_is_heard_from_the_cut(tmp_path: Path, backend: str,
                                                              settings: dict[str, bool]) -> None:
    """Variante AC-3 avancée de 1 007 ms : décodée depuis l'instant demandé (FFmpeg) ou entière puis coupée à la trame
    (natif, une trame au plus) ; aucun paquet de la source retiré à l'écoute."""
    config = _shift_donor(_config(tmp_path, Donor(), backend=backend), -1_007)
    master, donor = config.sources
    config = replace(config, sources=[master, replace(donor, tracks=[
        replace(track, orig_codec=track.codec, codec="AC3") if track.track_type == "audio" else track
        for track in donor.tracks])])
    placements = _check(config, **settings)
    assert placements[(1, "audio")].calibration.cuts_count == 0


def test_a_refused_track_makes_any_excerpt_indicative(tmp_path: Path) -> None:
    """Cible audio à coupes sans réécriture : refusée au lancement, même quand c'est la référence qu'on écoute."""
    config = _config(tmp_path, Donor(audio_late_s=0.5), backend="native", sync_calibrations={"1": _CUTS.to_dict()})
    workflow = _workflow(sync_rewrite_enabled=False)
    keys = {(source.file_index, track.track_type): (source.file_index, track.entry_id)
            for source in config.sources for track in source.tracks}
    plan = ListenPlan(config, workflow.sync_rewrite_settings(), target=keys[(1, "audio")], reference=keys[(0, "audio")])
    resolver = ListenResolver("ffmpeg", "ffprobe")
    heard = prepare_listening(resolver, plan, keys[(0, "audio")], 500, 3_000)
    assert not heard.audio.draft and "réécriture sync" in heard.draft
    allowed = ListenPlan(config, _workflow().sync_rewrite_settings(), target=keys[(1, "audio")],
                         reference=keys[(0, "audio")])
    assert resolver.refusal(allowed) == ""


@_BACKENDS
@pytest.mark.parametrize("mode", ["container", "physical"])
@pytest.mark.parametrize("offset_ms", [0, -1_500])
def test_image_subtitle_is_shown_where_the_output_shows_it(tmp_path: Path, backend: str, mode: str,
                                                           offset_ms: int) -> None:
    """PGS d'un donneur qui commence à +500 ms (coupes, ou décalage qui fait passer une image sous zéro) : les
    images de l'écoute (incrustation de l'aperçu vidéo) sont celles de la sortie réellement muxée, aux mêmes
    instants."""
    from core.subtitles.sources import read_bitmap_track
    from core.workflows.subtitle_sync_scan import bitmap_cue_track
    from tests.test_subtitles_pgs import clear, show, sup

    master = _media(tmp_path / "master.mkv", Donor(codec="ac3", subtitles=False), video=True, seed=3)
    sup_path = tmp_path / "vf.sup"
    sup_path.write_bytes(sup(*[item for at, rows in ((0.9, 2), (2.4, 3), (4.1, 4), (6.2, 5))
                               for item in ((at, show([[1] * (10 * rows)] * rows, x=100, y=900)),
                                            (at + 1.0, clear()))]))
    donor = tmp_path / "donneur.mkv"
    _ffmpeg("-f", "lavfi", "-i", f"anoisesrc=d=9:c=pink:r={_RATE}:a=0.5:seed=7", "-copyts", "-i", str(sup_path),
            "-map", "0:a", "-map", "1:s", "-c:a", "eac3", "-c:s", "copy", "-output_ts_offset", "0.5", str(donor))
    sources, order = [], []
    for index, path in enumerate((master, donor)):
        tracks = tracks_from_file_info(FileInspector().inspect(path), file_id=f"src-{index}")
        sources.append(SourceInput(path, index, tracks))
        order += [(index, track.mkv_tid, track.entry_id) for track in tracks if not index or track.track_type != "video"]
    calibration = _CUTS if offset_ms == 0 else SyncCalibration.linear(offset_ms)
    config = RemuxConfig(sources=sources, output=tmp_path / "sortie.mkv", track_order=order, keep_chapters=False,
                         mux_backend=backend, work_dir=tmp_path / "work", sync_mode=mode,
                         sync_calibrations={"1": calibration.to_dict()})
    workflow = _workflow()
    plan = ListenPlan(config, workflow.sync_rewrite_settings())
    state = wait_task(workflow.run(config), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    key = next((1, track.entry_id) for track in sources[1].tracks if track.track_type == "subtitle")
    placement = ListenResolver("ffmpeg", "ffprobe").place(plan, key)
    bitmap = read_bitmap_track(donor, 1)
    cues = bitmap_cue_track(donor, bitmap).cues
    shown = sorted(piece for cue in cues for piece in placement.shown(cue.start_ms, cue.end_ms))
    output = read_bitmap_track(config.output)  # premier sous-titre image de la sortie
    wanted = sorted((round(state.start_ns / 1e6), round(state.end_ns / 1e6)) for state in output.track.states
                    if state.key and state.end_ns is not None and state.end_ns > 0)
    assert len(shown) == len(wanted) and np.abs(np.array(shown) - np.array(wanted)).max() <= 2, (shown, wanted)


@_BACKENDS
@pytest.mark.parametrize("codec", ["vobsub", "pgs"])
def test_forced_offset_image_across_zero_is_shown_as_the_output_keeps_it(tmp_path: Path, backend: str,
                                                                          codec: str) -> None:
    """Sous-titre image en décalage conteneur forcé (A3) de −1,5 s : l'image à cheval sur zéro est montrée à l'écoute
    exactement comme la sortie la garde (paquet VobSub écarté, PGS repris à zéro par l'assemblage natif)."""
    from core.subtitles.sources import read_bitmap_track
    from core.workflows.subtitle_sync_scan import bitmap_cue_track
    from tests.test_subtitles_pgs import clear, show, sup
    from tests.test_subtitles_vobsub import _mkv as vobsub_mks
    from tests.test_subtitles_vobsub import shown as spu_shown

    if codec == "pgs":
        subtitle = tmp_path / "in.sup"
        subtitle.write_bytes(sup((1.0, show()), (3.0, clear()), (5.0, show(x=300)), (7.0, clear())))
    else:
        subtitle = tmp_path / "in.mks"
        vobsub_mks(subtitle, [(1000, None, spu_shown(176)), (5000, None, spu_shown(176, x=300))])
    source = tmp_path / "vobsub.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=9", "-copyts", "-i", str(subtitle), "-map", "0:v", "-map",
            "1:s", "-c:v", "ffv1", "-c:s", "copy", str(source))
    tracks = tracks_from_file_info(FileInspector().inspect(source), file_id="src")
    for track in tracks:
        if track.track_type == "subtitle":
            track.time_shift_ms, track.sync_rewrite_mode = -1500, "offset"
            key = (0, track.entry_id)
    config = RemuxConfig(sources=[SourceInput(source, 0, tracks)], output=tmp_path / "sortie.mkv",
                         track_order=[(0, track.mkv_tid, track.entry_id) for track in tracks], keep_chapters=False,
                         mux_backend=backend, work_dir=tmp_path / "work")
    workflow = _workflow()
    plan = ListenPlan(config, workflow.sync_rewrite_settings())
    state = wait_task(workflow.run(config), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    placement = ListenResolver("ffmpeg", "ffprobe").place(plan, key)
    cues = bitmap_cue_track(source, read_bitmap_track(source, 1)).cues
    shown = sorted(piece for cue in cues for piece in placement.shown(cue.start_ms, cue.end_ms))
    output = read_bitmap_track(config.output)
    wanted = sorted((round(item.start_ns / 1e6), round(item.end_ns / 1e6)) for item in output.track.states
                    if item.key and item.end_ns is not None and item.end_ns > 0)
    assert len(shown) == len(wanted) and np.abs(np.array(shown) - np.array(wanted)).max() <= 12, (shown, wanted)
