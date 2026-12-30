"""Politique de décodage FEL : garantie demandée, reprise unique sans décodage GPU, niveau des résultats."""
from __future__ import annotations

import dataclasses
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import pytest

from core.fel import decoding
from core.fel.context import FelExecution
from core.fel.devices import FelDevice, FelDevicePlan
from core.fel.engine import CaptureSession, FelCancelled, FelDecodeFailed, FelEngine, FelError, FelSource
from core.fel.preparation import relaunch_video
from core.workflows.encode.models import VideoEncodeSettings

RTX = FelDevice("b" * 32, "RTX", 0x10DE, 0, "discrete", 16 << 30, float64=True)
ARC = FelDevice("c" * 32, "Arc", 0x8086, 1, "discrete", 16 << 30, float64=True)
IGPU = FelDevice("a" * 32, "Radeon", 0x1002, 2, "integrated", 8 << 30, float64=True)
NEW = {"decode_guarantees": ["g0", "g1", "g1+"], "decode_failure_status": 6}


@pytest.fixture(autouse=True)
def _no_override(monkeypatch):
    monkeypatch.delenv("MVO_FEL_DECODE", raising=False)
    monkeypatch.setattr("core.fel.engine.automatic_gpu_allowed", lambda: True)


class _Lib:
    """Plugin simulé : ``statuses`` = statut de chaque passe (mesure, capture ou production)."""

    def __init__(self, *statuses: int, lost: bool = False, new: bool = True, opening: tuple[int, ...] = ()) -> None:
        self.statuses, self.lost, self.new, self.opening = list(statuses), lost, new, list(opening)
        self.passes: list[dict] = []
        self.destroyed = 0

    def mvo_fel_create(self, *_args):
        self.passes.append({})
        return len(self.passes)

    def __getattr__(self, name):
        if name.startswith("mvo_fel_set_"):
            if not self.new and "decode" in name:
                raise AttributeError(name)  # symbole absent des plugins antérieurs

            def setter(_handle, *values):
                self.passes[-1][name.removeprefix("mvo_fel_set_")] = values[0] if values else None
                return 0
            return setter
        raise AttributeError(name)

    def _next(self):
        self.status = self.statuses.pop(0)
        return self.status

    def mvo_fel_run(self, _handle, _write, _progress, _opaque):
        return self._next()

    def mvo_fel_capture_frame_size(self, _handle):
        self.status = self.opening.pop(0) if self.opening else 0
        return 0 if self.status else 6

    def mvo_fel_capture_pair(self, *_args):
        return self._next()

    def mvo_fel_last_status(self, _handle):
        return self.status

    def mvo_fel_error(self, _handle):
        return b"cause native"

    def mvo_fel_backend(self, _handle):
        return b"vulkan: RTX"

    def mvo_fel_statistics(self, _handle):
        level = self.passes[-1].get("decode_guarantee", b"g1").decode()
        return json.dumps({"decode_level": level, "device_lost": self.lost} if self.new else {}).encode()

    def mvo_fel_cancel(self, _handle):
        return None

    def mvo_fel_destroy(self, _handle):
        self.destroyed += 1


def _engine(lib: _Lib) -> FelEngine:
    engine = FelEngine.__new__(FelEngine)
    engine.lib = lib  # type: ignore[assignment]
    engine.capabilities = {"measure": ["base"], "device_selection": 1, "statistics": 1, "capture": ["pair"],
                           "precision": ["exact", "standard", "fast"], **(NEW if lib.new else {})}
    engine.devices = lambda: (RTX, ARC, IGPU)  # type: ignore[method-assign]
    return engine


def _measure(lib: _Lib, tmp_path: Path, **kwargs):
    return _engine(lib).measure(tmp_path / "f.mkv", 0, tmp_path / "s.jsonl", **kwargs)


# ── Règles ──────────────────────────────────────────────────────────────────
def test_levels_and_forced_cpu(monkeypatch):
    assert decoding.satisfies("unknown", "g1") and not decoding.satisfies("unknown", "g1+")
    assert not decoding.satisfies("g1", "g1+") and decoding.satisfies("g0", "g1+")
    assert decoding.satisfies("g0", "g0") and not decoding.satisfies("g1+", "g0")
    assert decoding.checked_level(3) == "unknown" == decoding.checked_level("g7")
    monkeypatch.setenv("MVO_FEL_DECODE", " CPU ")
    assert decoding.required_level("g1") == "g0"


@pytest.mark.parametrize("statistics,backend,expected", [
    ('{"decode_level": "g1+"}', "vulkan: RTX", "g1+"),
    ("{}", "cpu (libdovi)", "g0"),
    ("", "vulkan: RTX, décodage CPU (HEVC Main10)", "g0"),
    ("{}", "vulkan: RTX, décodage Vulkan Video vérifié (2 × 48 images)", "unknown"),
])
def test_level_of_a_result(statistics, backend, expected):
    assert decoding.result_level(statistics, backend) == expected


# ── Mesure ──────────────────────────────────────────────────────────────────
def test_measure_restarts_once_with_cpu_decoding(tmp_path):
    lib, log = _Lib(6, 0), Mock()
    (tmp_path / "s.jsonl").write_text("partiel")
    run = _measure(lib, tmp_path, device="auto", log=log)
    assert run.decode_level == "g0" and [p["decode_guarantee"] for p in lib.passes] == [b"g1", b"g0"]
    assert [p["device"] for p in lib.passes] == [b"auto", b"auto"] and lib.destroyed == 2
    assert not (tmp_path / "s.jsonl").exists()  # statistiques partielles effacées avant la reprise
    level, message = log.call_args.args
    assert level == "WARN" and "cause native" in message


def test_measure_after_a_lost_gpu_uses_another_one(tmp_path):
    lib = _Lib(6, 0, lost=True)
    _measure(lib, tmp_path, precision="exact")
    assert lib.passes[1]["device"] == ARC.uuid.encode()  # ni la carte perdue, ni l'iGPU en Lent


def test_restart_survives_a_failing_gpu_listing(tmp_path):
    lib = _Lib(6, 0, lost=True)
    engine = _engine(lib)
    engine.devices = Mock(side_effect=FelError("La liste des GPU FEL a changé"))  # type: ignore[method-assign]
    assert engine.measure(tmp_path / "f.mkv", 0, tmp_path / "s.jsonl").decode_level == "g0"
    assert lib.passes[1]["device"] == b"cpu"


@pytest.mark.parametrize("listed", [True, False])
def test_lost_card_known_by_uuid_spares_its_twin(tmp_path, listed):
    lib = _Lib(6, 0, lost=True)
    engine = _engine(lib)
    twin = dataclasses.replace(RTX, uuid="d" * 32)
    engine.devices = lambda: (RTX, twin) if listed else (twin,)  # type: ignore[method-assign]
    engine.measure(tmp_path / "f.mkv", 0, tmp_path / "s.jsonl", device=RTX.uuid)
    assert lib.passes[1]["device"] == twin.uuid.encode()


def test_measure_failing_twice_reports_the_cause(tmp_path):
    lib = _Lib(6, 6)
    with pytest.raises(FelDecodeFailed, match="cause native"):
        _measure(lib, tmp_path)
    assert len(lib.passes) == 2 == lib.destroyed


@pytest.mark.parametrize("status,error", [(1, FelError), (3, FelCancelled), (4, OSError)])
def test_other_measure_failures_are_never_restarted(tmp_path, status, error):
    lib = _Lib(status)
    with pytest.raises(error):
        _measure(lib, tmp_path)
    assert len(lib.passes) == 1


def test_forced_cpu_decoding_on_both_plugin_generations(tmp_path, monkeypatch):
    monkeypatch.setenv("MVO_FEL_DECODE", "cpu")
    recent, old = _Lib(0), _Lib(0, new=False)
    _measure(recent, tmp_path)
    _measure(old, tmp_path)
    assert recent.passes[0]["decode_guarantee"] == b"g0" and recent.passes[0]["device"] == b"auto"
    assert old.passes[0]["device"] == b"cpu"  # seul moyen d'éviter le décodage GPU avant 0.7.0


def test_old_plugin_keeps_its_behaviour(tmp_path):
    lib = _Lib(0, new=False)
    run = _measure(lib, tmp_path)
    assert lib.passes[0]["device"] == b"auto" and run.decode_level == "unknown"


# ── Session de capture ──────────────────────────────────────────────────────
def _session(lib: _Lib, **kwargs) -> CaptureSession:
    return CaptureSession(_engine(lib), Path("/f.mkv"), 0, frame_rate="24/1", **kwargs)


def test_capture_session_replays_the_request(tmp_path):
    lib, log = _Lib(0, 6, 0), Mock()
    session = _session(lib, log=log)
    session.capture_pair(1.0, 1)
    assert session.decode_level() == "g1+"
    assert session.capture_pair(2.0, 1).size == 12 and session.decode_level() == "g0"
    assert [p["decode_guarantee"] for p in lib.passes] == [b"g1+", b"g0"] and log.call_count == 1
    session.close()
    assert lib.destroyed == 2


def test_capture_session_opening_failure_is_restarted_too():
    lib = _Lib(0, opening=(6, 0), lost=True)
    session = _session(lib)
    session.capture_pair(1.0, 1)
    assert lib.passes[1]["decode_guarantee"] == b"g0" and lib.passes[1]["device"] == ARC.uuid.encode()
    session.close()


def test_capture_cancelled_during_the_failure_is_not_restarted():
    """Annulation de l'analyse : seul l'événement partagé est levé, jamais ``cancel`` de la session."""
    from core.hdr_inspection.fel_analyzer import plugin_capture

    cancel, lib = threading.Event(), _Lib(6)
    capture = plugin_capture(_engine(lib), Path("/f.mkv"), 0, ffmpeg_bin="ffmpeg", width=2, height=2,
                             frame_rate="24/1", cancelled=cancel)
    native = lib._next
    lib._next = lambda: (cancel.set(), native())[1]  # type: ignore[method-assign]
    with pytest.raises(FelCancelled):
        capture.pair(1.0, 1)  # type: ignore[attr-defined]
    assert len(lib.passes) == 1


def test_cancelled_capture_is_not_restarted():
    lib = _Lib(6)
    session = _session(lib)
    session.cancel()
    with pytest.raises(FelCancelled):
        session.capture_pair(1.0, 1)
    assert len(lib.passes) == 1


def test_old_plugin_captures_are_decoded_on_the_cpu():
    lib = _Lib(0, new=False)
    session = _session(lib)
    session.capture_pair(1.0, 1)
    assert lib.passes[0]["device"] == b"cpu"
    session.close()


# ── Production (encodage) ───────────────────────────────────────────────────
def test_producer_names_the_decoding_failure(tmp_path):
    lib = _Lib(6, lost=True)
    producer = FelSource(_engine(lib), tmp_path / "f.mkv", 0).start(Mock(), threading.Event())
    producer.finish()
    with pytest.raises(FelDecodeFailed) as raised:
        producer.check_error()
    assert raised.value.device_lost and lib.passes[0]["decode_guarantee"] == b"g1"
    assert "device" not in lib.passes[0]  # sans plan : choix du plugin


def _video(tmp_path: Path, plan: FelDevicePlan | None = None, **kwargs) -> VideoEncodeSettings:
    source = FelSource(_engine(_Lib()), tmp_path / "f.mkv", 0, device_plan=plan, **kwargs)
    return VideoEncodeSettings(bake_dovi_fel=True, max_cll="1200,300", fel_context=FelExecution(
        source, tmp_path / "rpu.bin", "1000,400", "source"))


def test_relaunch_keeps_the_fel_and_the_render_gpu(tmp_path):
    statistics = tmp_path / "statistics.jsonl"
    statistics.write_text("partiel")
    plan = FelDevicePlan("auto", (RTX, ARC), selected=RTX.uuid)
    video = _video(tmp_path, plan, statistics_path=statistics)
    again = relaunch_video(video, FelDecodeFailed("x"))
    assert again is not None and again.max_cll == "1200,300" and again.bake_dovi_fel
    source = again.fel_context.source
    assert source.decode == "g0" and source.statistics_path == statistics and not statistics.exists()
    assert source.device_plan.selected == RTX.uuid and source.device_plan is not plan
    assert relaunch_video(again, FelDecodeFailed("x")) is None  # une seule reprise
    assert relaunch_video(video, FelError("RPU illisible")) is None


def test_relaunch_after_a_lost_gpu_elects_another(tmp_path, monkeypatch):
    monkeypatch.setattr("core.fel.devices.probe_load", lambda _: {})
    monkeypatch.setattr("core.fel.devices.automatic_gpu_allowed", lambda: True)
    plan = FelDevicePlan(RTX.uuid, (RTX, ARC), selected=RTX.uuid)  # carte choisie par l'utilisateur
    again = relaunch_video(_video(tmp_path, plan), FelDecodeFailed("x", device_lost=True))
    key, release = again.fel_context.source.device_plan.acquire()
    release()
    assert key == ARC.uuid and plan.selected == RTX.uuid
    alone = FelDevicePlan("auto", (RTX,), selected=RTX.uuid).relaunch(lost=True)
    assert alone.acquire()[0] == "cpu"


def test_multi_track_restarts_with_the_fel_then_falls_back(tmp_path):
    from core.runner import TaskSignals
    from core.workflows.encode.models import EncodeConfig
    from core.workflows.encode.runtime.multi_video import MultiVideoPipelineRunner, PreparedVideoInput
    from core.workflows.encode.runtime_helpers import VideoTrackPrepSpec

    video = _video(tmp_path)
    spec = VideoTrackPrepSpec(0, video, tmp_path / "in.mkv", 0, 0)
    config = EncodeConfig(source=spec.source, output=tmp_path / "final.mkv", video=video)
    runner = MultiVideoPipelineRunner(SimpleNamespace(check_cancelled=Mock(), log_info=Mock()))
    prepared = (PreparedVideoInput([], tmp_path / "out.mkv", "0:v:0"), [])

    def attempts(*results):
        runner._prepare_multi_video_track = Mock(side_effect=list(results))
        runner.prepare_multi_video_track(config=config, spec=spec, work_dir=tmp_path, total_tracks=1,
                                         thread_count=2, signals=TaskSignals(), run_cmd=Mock())
        calls = runner._prepare_multi_video_track.call_args_list
        folders = [call.kwargs["work_dir"] for call in calls]
        assert len(set(folders)) == len(folders)
        return [call.kwargs["spec"].video.fel_context for call in calls]

    first, second = attempts(FelDecodeFailed("GPU perdu"), prepared)
    assert first.source.decode == "g1" and second.source.decode == "g0"
    contexts = attempts(FelDecodeFailed("GPU perdu"), FelError("EL illisible"), prepared)
    assert [context and context.source.decode for context in contexts] == ["g1", "g0", None]
    # Blu-ray : couche EL obligatoire, reprise en décodage processeur puis échec.
    spec = dataclasses.replace(spec, video=dataclasses.replace(video, bluray_dovi_el_type="FEL"))
    assert len(attempts(FelDecodeFailed("GPU perdu"), prepared)) == 2
    with pytest.raises(FelError):
        attempts(FelDecodeFailed("GPU perdu"), FelError("EL illisible"))


def test_nvencc_restarts_with_the_fel(tmp_path):
    from core.workflows.encode.runtime import nvencc_execution
    from tests.test_encode_runtime_failures import _Nvencc

    run = _Nvencc(tmp_path, fel_context=_video(tmp_path).fel_context, bake_dovi_fel=True)
    levels: list[str] = []

    def feed(cmd, video):
        levels.append(video.fel_context.source.decode)
        return cmd

    pipe = Mock(side_effect=[FelDecodeFailed("GPU perdu"), FelError("EL illisible")])
    outcome = run.run(patch.object(nvencc_execution.NvenccPipeExecutor, "run", pipe),
                      patch("core.fel.pipeline.with_fel_input", side_effect=feed))
    assert outcome.finished == [str(run.config.output)] and not outcome.failed
    assert levels == ["g1", "g0"] and pipe.call_count == 2
    warnings = [line for line in outcome.progress if line.startswith("[WARN]")]
    assert decoding.relaunch_message(FelDecodeFailed("GPU perdu")) in warnings[0]
    assert "reprise complète NVEncC sur le BL" in warnings[1]


# ── Transport direct ────────────────────────────────────────────────────────
@pytest.mark.parametrize("forced", [False, True])
def test_cpu_decoding_excludes_the_direct_transport(tmp_path, monkeypatch, forced):
    from core.fel import direct
    from core.pipeline_command import PipelineCommand

    monkeypatch.setattr(direct.sys, "platform", "linux")
    binary = tmp_path / "ffmpeg-fel"
    binary.touch()
    video = _video(tmp_path, FelDevicePlan(RTX.uuid, (RTX,)), decode="g1" if forced else "g0")
    video.fel_context.source.engine.direct_ffmpeg = binary
    video = dataclasses.replace(video, codec="hevc_nvenc", bit_depth="10")
    if forced:
        monkeypatch.setenv("MVO_FEL_DECODE", "cpu")
    fallback = PipelineCommand(["ffmpeg", "-i", "pipe:0"], [])
    assert direct.direct_command(fallback, ["ffmpeg", "-i", "f.mkv"], video, 2) is fallback


def test_direct_failure_marker_is_kept_from_the_stream(monkeypatch):
    """Message du filtre suivi de nombreuses lignes d'encodeur : absent des dernières lignes, reconnu quand même."""
    from contextlib import contextmanager

    from core.fel.direct import DirectFelCommand
    from core.runner import CommandError, ToolRunner

    cmd = DirectFelCommand.__new__(DirectFelCommand)

    @contextmanager
    def execution():
        yield ["ffmpeg-fel"]

    cmd.execution = execution  # type: ignore[method-assign]
    runner, lines = ToolRunner(), []
    invoke = ToolRunner._run_cmd

    def resolved(_cmd, *, progress_cb, **_kwargs):
        progress_cb("[mvo_fel] MVO_FEL_RECOVERABLE : décodage Vulkan Video interrompu")
        raise CommandError(["ffmpeg-fel"], 1, "Conversion failed!")

    monkeypatch.setattr(runner, "_run_cmd", resolved)
    with pytest.raises(FelDecodeFailed, match="Vulkan Video interrompu") as raised:
        invoke(runner, cmd, progress_cb=lines.append)
    assert raised.value.device_lost and len(lines) == 1


# ── Cache et rapport ────────────────────────────────────────────────────────
def test_caches_keep_only_sufficient_guarantees(tmp_path, monkeypatch):
    from core.hdr_inspection.cache import InspectionCache
    from core.hdr_inspection.fel_analyzer import FelReport, FelSample, Moment, summarise
    from core.hdr_inspection.measure import read_measurement
    from tests.test_hdr_edit import write_statistics

    media = tmp_path / "film.mkv"
    media.write_bytes(b"x")
    cache = InspectionCache(tmp_path / "cache")
    image = np.zeros((4, 6, 3), np.uint8)
    samples = [FelSample(float(i), {"tone": 1.0}, level) for i, level in enumerate(("g1+", "unknown", "g0", "g1"))]
    moments = tuple(Moment(s.time_s, 1.0, image, image, image, s.decode_level) for s in samples)
    cache.store_fel(media, 0, FelReport(None, tuple(samples), summarise(samples), moments))
    loaded = cache.load_fel(media, 0)
    assert [s.decode_level for s in loaded.samples] == ["g1+", "g0"] == [m.decode_level for m in loaded.moments]
    measurement = read_measurement(write_statistics(tmp_path / "s.jsonl", [100.0, 200.0]))
    for level in ("unknown", "g1"):
        cache.store_measurement(media, 0, dataclasses.replace(measurement, decode_level=level))
        assert cache.load_measurement(media, 0).decode_level == level
    monkeypatch.setenv("MVO_FEL_DECODE", "cpu")
    assert cache.load_measurement(media, 0) is None
    assert [s.decode_level for s in cache.load_fel(media, 0).samples] == ["g0"]
    forced = FelSample(9.0, {"tone": 1.0}, "g0")
    cache.store_fel(media, 0, FelReport(None, (forced,), summarise([forced]), ()))
    monkeypatch.delenv("MVO_FEL_DECODE")
    assert [s.time_s for s in cache.load_fel(media, 0).samples] == [0.0, 2.0, 9.0]  # instants g1+ gardés
    monkeypatch.setenv("MVO_FEL_DECODE", "cpu")
    cache.store_measurement(media, 0, dataclasses.replace(measurement, decode_level="g0"))
    assert cache.load_measurement(media, 0) is not None


def test_forced_cpu_recaptures_instants_without_their_thumbnails(tmp_path, monkeypatch):
    from core.hdr_inspection.cache import InspectionCache
    from core.hdr_inspection.fel_analyzer import FelReport, FelSample, Moment, summarise

    media = tmp_path / "film.mkv"
    media.write_bytes(b"x")
    cache, image = InspectionCache(tmp_path / "cache"), np.zeros((4, 6, 3), np.uint8)
    for time_s, level, score in ((1.0, "g0", 0.1), (2.0, "g1+", 9.0)):
        sample = FelSample(time_s, {"tone": 1.0}, level)
        cache.store_fel(media, 0, FelReport(None, (sample,), summarise([sample]),
                                            (Moment(time_s, score, image, image, image, level),)), moments=1)
    assert len(cache.load_fel(media, 0).samples) == 2
    monkeypatch.setenv("MVO_FEL_DECODE", "cpu")
    assert cache.load_fel(media, 0).samples == ()


def test_report_shows_the_weakest_guarantee():
    from core.hdr_inspection.fel_analyzer import FelReport, FelSample, summarise
    from core.hdr_inspection.report import _fel_data, _fel_html

    samples = tuple(FelSample(float(i), {"tone": 1.0}, level) for i, level in enumerate(("g0", "g1+", "g1+")))
    report = FelReport(None, samples, summarise(samples), ())
    data = _fel_data(report)
    assert data["decode_level"] == "g1+" and data["decode_levels"] == {"g1+": 2, "g0": 1}
    assert "(2)" in _fel_html(report)


def test_cancelled_analysis_is_reported_as_cancelled(tmp_path, monkeypatch):
    """Capture interrompue par l'annulation : « annulée », jamais « capture impossible »."""
    from core.config import AppConfig
    from core.hdr_inspection import InspectionReport, audit, build_snapshot
    from core.hdr_inspection import fel_analyzer
    from core.service.context import CancelToken
    from core.service.errors import ApiError, ErrorCode
    from core.service.ops import hdr
    from tests.test_hdr_inspection import _analyses
    from tests.test_hdr_studio import _FakeInspector

    media = tmp_path / "film.mkv"
    media.write_bytes(b"\x1a\x45\xdf\xa3")
    dovi, _ = _analyses(tmp_path, el_type="FEL", residual_off=False)
    snapshot = build_snapshot(_FakeInspector().inspect(media), 0)
    engine = _engine(_Lib())
    engine.capabilities["layers"] = ["base", "mapped", "reconstructed"]
    monkeypatch.setattr(FelEngine, "installed", classmethod(lambda cls: engine))
    token = CancelToken()

    def capture(*_args):
        token.cancel()
        raise FelCancelled()

    monkeypatch.setattr(fel_analyzer, "plugin_capture", lambda *_a, **_k: capture)
    with pytest.raises(ApiError) as raised:
        hdr.fel_analysis(AppConfig(), InspectionReport(snapshot, dovi, None, audit(snapshot, dovi), dynamic=True),
                         interval_s=60, survival=None, ffmpeg="ffmpeg", threads=1, logger=Mock(), token=token)
    assert raised.value.code == ErrorCode.CANCELLED
