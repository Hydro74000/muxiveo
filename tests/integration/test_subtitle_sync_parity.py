"""Appariement des sous-titres (lot A4) : une même paire mesurée par chaque appelant donne la même synchro.

Deux MKV réels (FFmpeg, FFprobe) : master = vidéo + SRT fre + SRT eng, donneur = vidéo + SRT eng décalé. Synchro
Studio, clic droit du panneau Conteneur, jobs, ``sync.scan`` (service et CLI), Hybrid matrice et paires : mêmes
flux, mêmes options, même calibration. Sélecteur par langue (``0:s:m:language:eng``) sur deux MKV avec audio et
sous-titres : CLI et service, FFprobe réel.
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


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


@pytest.fixture(scope="module")
def pair(tmp_path_factory):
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
    audio = ["-f", "lavfi", "-i", "sine=frequency=440:duration=600"]
    master_av, donor_av = folder / "master_av.mkv", folder / "donor_av.mkv"
    for path, first, second in ((master_av, fre, eng), (donor_av, _srt(folder / "fre_late.srt",
                                                                      _shifted(film_fr, -SHIFT_MS)), late)):
        _ffmpeg(*video, *audio, "-i", str(first), "-i", str(second), "-map", "0:v", "-map", "1:a", "-map", "2:s",
                "-map", "3:s", "-c:v", "ffv1", "-c:a", "ac3", "-c:s", "srt", "-metadata:s:s:0", "language=fre",
                "-metadata:s:s:1", "language=eng", str(path))
    return SimpleNamespace(master=master, donor=donor, master_av=master_av, donor_av=donor_av)


def _sub(tid: int, language: str, file_id: str) -> TrackEntry:
    entry = TrackEntry(tid, "subtitle", "SubRip", "", language, "", file_id=file_id)
    entry.orig_codec = "subrip"
    return entry


def _video(file_id: str) -> TrackEntry:
    return TrackEntry(0, "video", "FFV1", "", "und", "", file_id=file_id)


@pytest.fixture
def recorded(monkeypatch):
    """Mesures réelles relevées : (référence, flux, cible, flux, calibration)."""
    original = SubtitleSyncScanner.measure
    records: list[tuple] = []

    def spy(self, ref_path, ref_stream, target_path, target_stream, **kwargs):
        measurement = original(self, ref_path, ref_stream, target_path, target_stream, **kwargs)
        records.append((Path(ref_path).name, str(ref_stream).removeprefix("0:"), Path(target_path).name,
                        str(target_stream).removeprefix("0:"), measurement.calibration))
        return measurement

    monkeypatch.setattr(SubtitleSyncScanner, "measure", spy)
    return records


def _config() -> SimpleNamespace:
    return SimpleNamespace(tool_ffmpeg="ffmpeg", tool_ffprobe="ffprobe", sync_cadence_auto_apply=True,
                           sync_cadence_audio_method="auto")


def _studio(pair, monkeypatch) -> None:
    from typing import Any, cast

    from PySide6.QtCore import QCoreApplication

    from ui.panels.remux_panel.widgets import sync_studio_dialog as studio_module

    monkeypatch.setattr(studio_module.SyncStudioDialog, "_load_segment_audio_async", lambda *_a, **_k: None)
    monkeypatch.setattr(studio_module.SyncStudioDialog, "_resolve_cadence_method", lambda *_a, **_k: None)
    dialog = studio_module.SyncStudioDialog(
        target_entry=_sub(1, "eng", "src1"), target_source_path=pair.donor, target_stream_index=1,
        reference_entry=_sub(2, "eng", "src0"), reference_source_path=pair.master, reference_stream_index=2,
    )
    dialog._executor = cast(Any, SimpleNamespace(submit=lambda callback: callback(), shutdown=lambda **_k: None))
    dialog._run_auto_subtitle_sync()
    QCoreApplication.processEvents()
    dialog.close()


def _right_click(pair, monkeypatch) -> None:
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


def _jobs(pair) -> None:
    from core.jobs.source_sync import measure_pair

    ref_track, tgt_track = _sub(2, "eng", "src0"), _sub(1, "eng", "src1")
    measure_pair(SourceInput(pair.master, 0, [_sub(1, "fre", "src0"), ref_track]), ref_track,
                 SourceInput(pair.donor, 1, [tgt_track]), tgt_track, kind="subtitle", mode="auto", config=_config(),
                 options=None, logger=SimpleNamespace(emit=lambda *a, **k: None))


def _service(request: dict):
    from core.service import ExecutionContext, ListSink
    from core.service.catalog import CATALOG
    from core.service.operations import call

    return call(CATALOG, "sync.scan", request, ExecutionContext.create(_config(), ListSink()))


def _hybrid_matrix(pair, monkeypatch, tmp_path) -> None:
    from cli.logging import Logger
    from cli.options import CommonOptions
    from core.workflows.hybrid_matrix import (
        HybridRecipe, MatrixEpisode, MatrixSource, SourceRole, prepare_matrix_episode,
    )
    from tests.test_hybrid_matrix import _selected_plan

    master_tracks = [_video("src0"), _sub(1, "fre", "src0"), _sub(2, "eng", "src0")]
    donor_tracks = [_video("src1"), _sub(1, "eng", "src1")]

    def build(job, config, options, logger, *, select_tracks, **_kwargs):
        return _selected_plan(job, select_tracks, (pair.master, master_tracks), (pair.donor, donor_tracks))

    monkeypatch.setattr("core.jobs.remux_config.build_remux_config", build)
    episode = MatrixEpisode(master_file=pair.master,
                            donor_files=[(MatrixSource("d0", pair.donor, SourceRole.DONOR), pair.donor)])
    recipe = HybridRecipe(sync_strategy="auto", sync_mode="container", donor_sub_langs=["eng"])
    prepare_matrix_episode(episode, recipe, tmp_path / "out",
                           _config(), CommonOptions(sync_mode="container"), Logger(), calibrate=True)


def _hybrid_pairs(pair, tmp_path) -> None:
    from core.jobs.hybrid_pairs import HybridOptions, HybridSteps, prepare_pair
    from core.jobs.options import CommonOptions
    from core.workflows.hybrid import HybridPair
    from core.workflows.remux_models import RemuxConfig

    def build(job, config, options, logger, **_k):
        sources = [SourceInput(pair.master, 0, [_video("src0"), _sub(1, "fre", "src0"), _sub(2, "eng", "src0")]),
                   SourceInput(pair.donor, 1, [_video("src1"), _sub(1, "eng", "src1")])]
        return RemuxConfig(sources, tmp_path / "pairs.mkv", [(0, 0), (0, 1), (0, 2), (1, 1)])

    steps = HybridSteps(build=build, load_profile=None, build_profile=None, audio_scanner=None,  # type: ignore[arg-type]
                        run=None, preview=None)  # type: ignore[arg-type]
    prepare_pair(HybridPair(pair.master, pair.donor, 1, 1), HybridOptions(tmp_path, CommonOptions(sync_mode="container")),
                 _config(), SimpleNamespace(emit=lambda *a, **k: None), steps)  # type: ignore[arg-type]


def test_every_caller_measures_the_same_pair_the_same_way(pair, recorded, monkeypatch, tmp_path):
    callers = {
        "studio": lambda: _studio(pair, monkeypatch),
        "clic droit": lambda: _right_click(pair, monkeypatch),
        "jobs": lambda: _jobs(pair),
        "sync.scan": lambda: _service({"ref": str(pair.master), "target": str(pair.donor), "type": "subtitle"}),
        "Hybrid matrice": lambda: _hybrid_matrix(pair, monkeypatch, tmp_path),
        "Hybrid paires": lambda: _hybrid_pairs(pair, tmp_path),
    }
    results = {}
    for name, run in callers.items():
        recorded.clear()
        run()
        assert len(recorded) == 1, name
        results[name] = recorded[0]
    expected = ("master.mkv", "2", "donor.mkv", "1")
    for name, (*streams, calibration) in results.items():
        assert tuple(streams) == expected, name
        assert calibration == results["jobs"][4], name
    assert abs(results["jobs"][4].segments[0].shift_ms - SHIFT_MS) <= 1


def test_language_specifier_on_audio_and_subtitle_files_cli_and_service(pair, capsys):
    from cli.hybrid import cmd_sync_scan
    from cli.logging import Logger
    from cli.parser import build_parser
    from core.config import AppConfig

    selector = "0:s:m:language:eng"
    service = _service({"ref": str(pair.master_av), "target": str(pair.donor_av), "type": "subtitle",
                        "stream_ref": selector, "stream_target": selector})
    args = build_parser().parse_args(["sync-scan", "--ref", str(pair.master_av), "--target", str(pair.donor_av),
                                      "--type", "subtitle", "--stream-ref", selector, "--stream-target", selector])
    assert cmd_sync_scan(args, AppConfig(), Logger()) == 0
    printed = SyncCalibration.from_dict(json.loads(capsys.readouterr().out.strip()))
    assert printed == SyncCalibration.from_dict(service.calibration)
    assert abs(printed.segments[0].shift_ms - SHIFT_MS) <= 1
    assert service.subtitle_match is not None and service.subtitle_match.method == "text"
    # Type déduit du sélecteur : même mesure.
    auto = _service({"ref": str(pair.master_av), "target": str(pair.donor_av), "type": "auto",
                     "stream_ref": selector, "stream_target": selector})
    assert SyncCalibration.from_dict(auto.calibration) == printed
