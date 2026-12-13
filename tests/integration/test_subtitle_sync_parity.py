"""Appariement des sous-titres (lot A4) : une même paire mesurée par chaque appelant donne la même synchro.

MKV réels (FFmpeg, FFprobe) : master = vidéo + SRT fre + SRT eng (appariement), ou vidéo + audio dont l'énergie suit
les répliques (mesure acoustique) ; donneur = vidéo + SRT eng décalé. Synchro Studio, clic droit du panneau Conteneur
(référence sous-titre seulement : règle « même type »), jobs, ``sync.scan``, Hybrid matrice et paires : mêmes flux,
mêmes options (détection des coupes active), même calibration. Sélecteur par langue (``0:s:m:language:…``) sur deux
MKV avec audio et sous-titres de décalages différents : CLI et service, FFprobe réel.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.workflows.remux_models import SourceInput, TrackEntry
from core.workflows.subtitle_sync_scan import SubtitleSyncScanner
from core.workflows.sync_calibration import SyncCalibration
from tests.test_subtitle_sync_callers import _film, _shifted, _srt

pytestmark = [
    pytest.mark.skipif(not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")), reason="FFmpeg et ffprobe requis"),
    pytest.mark.usefixtures("qt_app"),
]

SHIFT_MS = 900
FRENCH_SHIFT_MS = 1_500


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


@pytest.fixture(scope="module")
def pair(tmp_path_factory):
    import wave

    import numpy as np

    folder = tmp_path_factory.mktemp("subtitle-parity")
    film_fr, film_en = _film(seed=21), _film(seed=22)
    fre, eng = _srt(folder / "fre.srt", film_fr), _srt(folder / "eng.srt", film_en)
    late = _srt(folder / "eng_late.srt", _shifted(film_en, -SHIFT_MS))
    video = ["-f", "lavfi", "-i", "color=s=32x32:r=25:d=600"]
    master, donor = folder / "master.mkv", folder / "donor.mkv"
    _ffmpeg(*video, "-i", str(fre), "-i", str(eng), "-map", "0:v", "-map", "1:s", "-map", "2:s", "-c:v", "ffv1",
            "-c:s", "srt", "-metadata:s:s:0", "language=fre", "-metadata:s:s:1", "language=eng", str(master))
    _ffmpeg(*video, "-i", str(late), "-map", "0:v", "-map", "1:s", "-c:v", "ffv1", "-c:s", "srt",
            "-metadata:s:s:0", "language=eng", str(donor))
    # Audio « parlé » (doublage français calé sur les répliques anglaises : salves de 440 Hz), silence ailleurs.
    rate = 8_000
    samples = np.zeros(600 * rate, dtype=np.float32)
    for start, end, _text in film_en:
        a, b = int(start * rate / 1000), int(end * rate / 1000)
        samples[a:b] = 0.5 * np.sin(2 * np.pi * 440 * np.arange(b - a) / rate)
    speech = folder / "speech.wav"
    with wave.open(str(speech), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes((samples * 32767).astype("<i2").tobytes())
    master_audio = folder / "master_audio.mkv"
    _ffmpeg(*video, "-i", str(speech), "-map", "0:v", "-map", "1:a", "-c:v", "ffv1", "-c:a", "flac",
            str(master_audio))
    audio = ["-f", "lavfi", "-i", "sine=frequency=440:duration=600"]
    master_av, donor_av = folder / "master_av.mkv", folder / "donor_av.mkv"
    fre_late = _srt(folder / "fre_late.srt", _shifted(film_fr, -FRENCH_SHIFT_MS))
    for path, first, second in ((master_av, fre, eng), (donor_av, fre_late, late)):
        _ffmpeg(*video, *audio, "-i", str(first), "-i", str(second), "-map", "0:v", "-map", "1:a", "-map", "2:s",
                "-map", "3:s", "-c:v", "ffv1", "-c:a", "ac3", "-c:s", "srt", "-metadata:s:s:0", "language=fre",
                "-metadata:s:s:1", "language=eng", str(path))
    return SimpleNamespace(master=master, donor=donor, master_audio=master_audio, master_av=master_av,
                           donor_av=donor_av)


def _sub(tid: int, language: str, file_id: str) -> TrackEntry:
    entry = TrackEntry(tid, "subtitle", "SubRip", "", language, "", file_id=file_id)
    entry.orig_codec = "subrip"
    return entry


def _video(file_id: str) -> TrackEntry:
    return TrackEntry(0, "video", "FFV1", "", "und", "", file_id=file_id)


def _audio(file_id: str) -> TrackEntry:
    entry = TrackEntry(1, "audio", "FLAC", "", "fre", "", file_id=file_id)  # autre langue : donneur gardé
    entry.orig_codec = "flac"
    return entry


def _master(pair, kind: str, file_id: str) -> tuple[Path, list[TrackEntry], TrackEntry]:
    """(fichier, pistes, référence) du master selon la nature de la référence."""
    if kind == "audio":
        tracks = [_video(file_id), _audio(file_id)]
        return pair.master_audio, tracks, tracks[1]
    tracks = [_video(file_id), _sub(1, "fre", file_id), _sub(2, "eng", file_id)]
    return pair.master, tracks, tracks[2]


@pytest.fixture
def recorded(monkeypatch):
    """Mesures réelles relevées : (référence, flux, cible, flux, détection des coupes, calibration)."""
    original = SubtitleSyncScanner.measure
    records: list[tuple] = []

    def spy(self, ref_path, ref_stream, target_path, target_stream, **kwargs):
        measurement = original(self, ref_path, ref_stream, target_path, target_stream, **kwargs)
        records.append((Path(ref_path).name, str(ref_stream).removeprefix("0:"), Path(target_path).name,
                        str(target_stream).removeprefix("0:"), kwargs.get("detect_cuts"), measurement.calibration))
        return measurement

    monkeypatch.setattr(SubtitleSyncScanner, "measure", spy)
    return records


def _config() -> SimpleNamespace:
    return SimpleNamespace(tool_ffmpeg="ffmpeg", tool_ffprobe="ffprobe", sync_cadence_auto_apply=True,
                           sync_cadence_audio_method="auto")


def _studio(pair, kind, monkeypatch) -> None:
    from typing import Any, cast

    from PySide6.QtCore import QCoreApplication

    from ui.panels.remux_panel.widgets import sync_studio_dialog as studio_module

    monkeypatch.setattr(studio_module.SyncStudioDialog, "_load_segment_audio_async", lambda *_a, **_k: None)
    monkeypatch.setattr(studio_module.SyncStudioDialog, "_resolve_cadence_method", lambda *_a, **_k: None)
    path, _tracks, reference = _master(pair, kind, "src0")
    dialog = studio_module.SyncStudioDialog(
        target_entry=_sub(1, "eng", "src1"), target_source_path=pair.donor, target_stream_index=1,
        reference_entry=reference, reference_source_path=path, reference_stream_index=int(reference.mkv_tid),
    )
    dialog._executor = cast(Any, SimpleNamespace(submit=lambda callback: callback(), shutdown=lambda **_k: None))
    dialog._run_auto_subtitle_sync()
    QCoreApplication.processEvents()
    dialog.close()


def _right_click(pair, kind, monkeypatch) -> None:
    from PySide6.QtWidgets import QDialog

    from core.config import AppConfig
    from tests.test_remux import _COLOR_A, _file_info, _subtitle
    from tests.test_remux import _video as _video_track
    from ui.panels.remux_panel import RemuxPanel, SourceFile

    panel = RemuxPanel(AppConfig())
    try:
        layout = {"A": (pair.master, [_sub(1, "fre", "A"), _sub(2, "eng", "A")]),
                  "B": (pair.donor, [_sub(1, "eng", "B")])}
        for name, (path, entries) in layout.items():
            info = _file_info(path=path, videos=[_video_track(index=0, codec="ffv1", frame_rate="25")],
                              subs=[_subtitle(index=entry.mkv_tid, language=entry.language) for entry in entries])
            panel._source_files.append(SourceFile(id=name, path=path, color=_COLOR_A, info=info, tracks=entries))
            panel._source_names[name] = path.name
            panel._source_colors[name] = _COLOR_A
            panel._track_table.append_tracks(_COLOR_A, entries)
        monkeypatch.setattr(panel._executor, "submit", lambda callback: callback())
        monkeypatch.setattr("ui.panels.remux_panel.panel._AudioSyncReferenceDialog",
                            lambda choices, **_k: SimpleNamespace(exec=lambda: QDialog.DialogCode.Accepted,
                                                                  selected_entry=lambda: layout["A"][1][1]))
        panel._on_subtitle_sync_requested(layout["B"][1][0])
    finally:
        panel.close()


def _jobs(pair, kind) -> None:
    from core.jobs.options import CommonOptions
    from core.jobs.source_sync import measure_pair

    path, tracks, reference = _master(pair, kind, "src0")
    target = _sub(1, "eng", "src1")
    measure_pair(SourceInput(path, 0, tracks), reference, SourceInput(pair.donor, 1, [_video("src1"), target]),
                 target, kind="auto", mode="auto", config=_config(), options=CommonOptions(detect_cuts=True),
                 logger=SimpleNamespace(emit=lambda *a, **k: None))


def _service(request: dict):
    from core.service import ExecutionContext, ListSink
    from core.service.catalog import CATALOG
    from core.service.operations import call

    return call(CATALOG, "sync.scan", request, ExecutionContext.create(_config(), ListSink()))


def _hybrid_matrix(pair, kind, monkeypatch, tmp_path) -> None:
    from cli.logging import Logger
    from cli.options import CommonOptions
    from core.workflows.hybrid_matrix import (
        HybridRecipe, MatrixEpisode, MatrixSource, SourceRole, prepare_matrix_episode,
    )
    from tests.test_hybrid_matrix import _selected_plan

    path, master_tracks, _reference = _master(pair, kind, "src0")
    donor_tracks = [_video("src1"), _sub(1, "eng", "src1")]

    def build(job, config, options, logger, *, select_tracks, **_kwargs):
        return _selected_plan(job, select_tracks, (path, master_tracks), (pair.donor, donor_tracks))

    monkeypatch.setattr("core.jobs.remux_config.build_remux_config", build)
    episode = MatrixEpisode(master_file=path,
                            donor_files=[(MatrixSource("d0", pair.donor, SourceRole.DONOR), pair.donor)])
    recipe = HybridRecipe(sync_strategy="auto", sync_mode="container", donor_sub_langs=["eng"],
                          keep_master_audio_langs=["fre"])
    prepare_matrix_episode(episode, recipe, tmp_path / "out", _config(), CommonOptions(sync_mode="container"),
                           Logger(), calibrate=True, detect_cuts=True)


def _hybrid_pairs(pair, kind, tmp_path) -> None:
    from core.jobs.hybrid_pairs import HybridOptions, HybridSteps, prepare_pair
    from core.jobs.options import CommonOptions
    from core.workflows.hybrid import HybridPair
    from core.workflows.remux_models import RemuxConfig

    path, master_tracks, _reference = _master(pair, kind, "src0")

    def build(job, config, options, logger, **_k):
        sources = [SourceInput(path, 0, master_tracks), SourceInput(pair.donor, 1, [_video("src1"),
                                                                                    _sub(1, "eng", "src1")])]
        order = [(0, int(track.mkv_tid)) for track in master_tracks] + [(1, 1)]
        return RemuxConfig(sources, tmp_path / "pairs.mkv", order)

    steps = HybridSteps(build=build, load_profile=None, build_profile=None, audio_scanner=None,  # type: ignore[arg-type]
                        run=None, preview=None)  # type: ignore[arg-type]
    options = HybridOptions(tmp_path, CommonOptions(sync_mode="container", detect_cuts=True))
    prepare_pair(HybridPair(path, pair.donor, 1, 1), options, _config(),  # type: ignore[arg-type]
                 SimpleNamespace(emit=lambda *a, **k: None), steps)  # type: ignore[arg-type]


@pytest.mark.parametrize("kind", ["subtitle", "audio"])
def test_every_caller_measures_the_same_pair_the_same_way(pair, recorded, monkeypatch, tmp_path, kind):
    path, _tracks, reference = _master(pair, kind, "src0")
    callers = {
        "studio": lambda: _studio(pair, kind, monkeypatch),
        "jobs": lambda: _jobs(pair, kind),
        "sync.scan": lambda: _service({"ref": str(path), "target": str(pair.donor), "type": "subtitle",
                                       "detect_cuts": True}),
        "Hybrid matrice": lambda: _hybrid_matrix(pair, kind, monkeypatch, tmp_path),
        "Hybrid paires": lambda: _hybrid_pairs(pair, kind, tmp_path),
    }
    if kind == "subtitle":  # Conteneur : référence du même type que la cible
        callers["clic droit"] = lambda: _right_click(pair, kind, monkeypatch)
    results = {}
    for name, run in callers.items():
        recorded.clear()
        run()
        assert len(recorded) == 1, name
        results[name] = recorded[0]
    expected = (path.name, str(reference.mkv_tid), "donor.mkv", "1")
    calibration = results["jobs"][5]
    for name, (*streams, detect_cuts, measured) in results.items():
        assert tuple(streams) == expected, name
        if kind == "subtitle":
            assert detect_cuts is True, name
        assert measured == calibration, name
    assert abs(calibration.segments[0].shift_ms - SHIFT_MS) <= (1 if kind == "subtitle" else 20)


def test_language_specifier_on_audio_and_subtitle_files_cli_and_service(pair, capsys):
    from cli.hybrid import cmd_sync_scan
    from cli.logging import Logger
    from cli.parser import build_parser
    from core.config import AppConfig

    for language, shift in (("eng", SHIFT_MS), ("fre", FRENCH_SHIFT_MS)):
        selector = f"0:s:m:language:{language}"
        service = _service({"ref": str(pair.master_av), "target": str(pair.donor_av), "type": "subtitle",
                            "stream_ref": selector, "stream_target": selector})
        args = build_parser().parse_args(["sync-scan", "--ref", str(pair.master_av), "--target", str(pair.donor_av),
                                          "--type", "subtitle", "--stream-ref", selector, "--stream-target", selector])
        assert cmd_sync_scan(args, AppConfig(), Logger()) == 0
        printed = SyncCalibration.from_dict(json.loads(capsys.readouterr().out.strip()))
        assert printed == SyncCalibration.from_dict(service.calibration)
        assert abs(printed.segments[0].shift_ms - shift) <= 1, language
        assert service.subtitle_match is not None and service.subtitle_match.method == "text"
        # Type déduit du sélecteur : même mesure.
        auto = _service({"ref": str(pair.master_av), "target": str(pair.donor_av), "type": "auto",
                         "stream_ref": selector, "stream_target": selector})
        assert SyncCalibration.from_dict(auto.calibration) == printed


def test_ffmpeg_establishes_absent_streams_when_probes_fail(pair):
    """Lecteur des mesures interrogé quand les sondes n'ont rien établi : absence et présence, SRT autonome et MKV."""
    from core.workflows.subtitle_sync_scan import ffmpeg_stream_absent

    late = pair.master.parent / "eng_late.srt"
    assert ffmpeg_stream_absent("ffmpeg", late, "0:s:m:language:fra") is True
    assert ffmpeg_stream_absent("ffmpeg", late, "0:s:0") is False
    assert ffmpeg_stream_absent("ffmpeg", pair.master_av, "0:a:99") is True
    assert ffmpeg_stream_absent("ffmpeg", pair.master_av, "0:s:m:language:eng") is False
    assert ffmpeg_stream_absent("ffmpeg", pair.master_av, "0:a:0") is False
