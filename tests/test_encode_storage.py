"""Espace disque d'un encodage : prévision par étape et par volume, contrôle avant écriture, disque plein."""
from __future__ import annotations

import errno
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.runner import CommandError, TaskCancelledError
from core.workflows.encode.models import AudioTrackSettings, EncodeConfig, EncodeError, QualityMode, VideoEncodeSettings
from core.workflows.encode.runtime import storage_guard
from core.workflows.encode.runtime.storage_guard import (
    TrackStorage, WriteSpace, disk_full_error, storage_forecast, storage_phases, volume_key,
)
from core.workflows.encode.workflow import EncodeWorkflow

GB = 1000 ** 3
pytestmark = pytest.mark.usefixtures("french_messages")


def _free(monkeypatch, values):
    """Place libre successive (la dernière se répète)."""
    left = list(values)
    monkeypatch.setattr(storage_guard.shutil, "disk_usage",
                        lambda _path: SimpleNamespace(free=left.pop(0) if len(left) > 1 else left[0]))


def _phases(config: EncodeConfig, streams: dict[int, dict], monkeypatch, workflow: EncodeWorkflow | None = None):
    workflow = workflow or EncodeWorkflow()
    monkeypatch.setattr(workflow, "_stream_info", lambda _path, index: streams.get(index, {}))
    phases, estimated = workflow._storage_phases(config)
    return phases, estimated


def _source(tmp_path: Path, size: int, name: str = "film.mkv") -> Path:
    path = tmp_path / name
    with path.open("wb") as handle:
        handle.truncate(size)  # fichier creux
    return path


# ── Étapes ───────────────────────────────────────────────────────────────────
def test_phases_of_each_route():
    def peak(track, **kwargs):
        phases = storage_phases([track], output_bytes=0, **kwargs)
        return max(phase.work_bytes for phase in phases)

    assert peak(TrackStorage(10, 60, "direct")) == 0
    assert peak(TrackStorage(10, 60, "video")) == 10
    assert peak(TrackStorage(10, 60, "video", rewritten=True)) == 20  # vidéo réécrite pour l'assemblage FFmpeg
    assert peak(TrackStorage(60, 60, "normalize")) == 60
    assert peak(TrackStorage(60, 60, "normalize", rewritten=True)) == 120
    assert peak(TrackStorage(10, 60, "video", rewritten=True), prepared_bytes=140, kept_bytes=70) == 140
    assert peak(TrackStorage(50, 60, "video", rewritten=True), prepared_bytes=140, kept_bytes=70) == 170


def test_parallel_tracks_add_their_peaks():
    tracks = [TrackStorage(10, 60, "video", rewritten=True), TrackStorage(30, 60, "video", rewritten=True)]
    one = storage_phases(tracks, output_bytes=40)
    both = storage_phases(tracks, output_bytes=40, parallel=2)
    assert one[0].work_bytes == 10 + 30 + 30  # résultats gardés + plus gros pic
    assert both[0].work_bytes == 2 * (10 + 30)
    assert both[-1].work_bytes == 40 and both[-1].output_bytes == 40


def test_same_volume_adds_the_output_to_the_kept_files(tmp_path, monkeypatch):
    phases = storage_phases([TrackStorage(10 * GB, 60 * GB, "video", rewritten=True)], output_bytes=15 * GB)
    same = storage_forecast(phases, estimated=False, work_dir=tmp_path, output_dir=tmp_path).requirement
    assert same.same_volume and 25 * GB < same.work_bytes < 27 * GB
    monkeypatch.setattr(storage_guard, "volume_key", lambda path: str(path))
    apart = storage_forecast(phases, estimated=False, work_dir=tmp_path / "a", output_dir=tmp_path / "b").requirement
    assert not apart.same_volume and 20 * GB < apart.work_bytes < 21 * GB and 15 * GB < apart.output_bytes < 16 * GB


def test_direct_output_counts_only_the_output_volume(tmp_path):
    phases = storage_phases([TrackStorage(10 * GB, 60 * GB, "direct")], output_bytes=15 * GB)
    need = storage_forecast(phases, estimated=True, work_dir=tmp_path, output_dir=tmp_path).requirement
    assert need.work_bytes == 0 and need.output_bytes > 15 * GB


# ── Tailles tirées de la configuration ───────────────────────────────────────
def test_bitrate_and_source_statistics_give_the_sizes(tmp_path, monkeypatch):
    source = _source(tmp_path, 70 * GB)
    video = VideoEncodeSettings(codec="libx265", copy_dv=True, quality_mode=QualityMode.BITRATE, bitrate_kbps=40_000)
    config = EncodeConfig(source=source, output=tmp_path / "o.mkv", video=video, duration_s=8000.0, copy_subtitles=False,
                          audio_tracks=[AudioTrackSettings(stream_index=1, codec="copy")])
    streams = {0: {"tags": {"NUMBER_OF_BYTES": str(60 * GB)}}, 1: {"bit_rate": "4000000"}}
    phases, estimated = _phases(config, streams, monkeypatch)
    assert not estimated  # débit demandé et audio mesuré
    assert phases[0].work_bytes == 2 * 40 * GB
    assert phases[-1].work_bytes == 40 * GB
    assert 44 * GB < phases[-1].output_bytes < 45 * GB  # vidéo 40 + audio 4 + conteneur

    config.video.quality_mode, config.video.crf = QualityMode.CRF, 18
    phases, estimated = _phases(config, streams, monkeypatch)
    assert estimated and phases[0].work_bytes == 2 * 60 * GB  # sans débit cible : flux source


def test_mp4_metadata_need_no_copy_and_target_size_bounds_the_output(tmp_path, monkeypatch):
    source = _source(tmp_path, 20 * GB, "film.mp4")
    video = VideoEncodeSettings(codec="libx265", copy_dv=True, quality_mode=QualityMode.SIZE, target_size_mb=4096)
    config = EncodeConfig(source=source, output=tmp_path / "o.mkv", video=video, duration_s=8000.0,
                          copy_subtitles=False)
    phases, estimated = _phases(config, {0: {"bit_rate": "19000000"}}, monkeypatch)
    assert not estimated
    assert phases[0].work_bytes == pytest.approx(2 * 4096 * 1024 ** 2, rel=0.011)  # rien de la source sur disque
    assert phases[-1].output_bytes == pytest.approx(4096 * 1024 ** 2, rel=0.011)


def test_target_size_leaves_out_a_copy_of_unknown_rate(tmp_path, monkeypatch):
    """La piste copiée au débit inconnu n'est pas déduite de la cible : elle s'y ajoute, en estimation."""
    source, second = _source(tmp_path, 20 * GB), _source(tmp_path, 6 * GB, "copie.mkv")
    first = VideoEncodeSettings(codec="libx265", quality_mode=QualityMode.SIZE, target_size_mb=4096, source_path=source)
    copied = VideoEncodeSettings(codec="copy", source_path=second)
    config = EncodeConfig(source=source, output=tmp_path / "o.mkv", video=first, video_tracks=[first, copied],
                          target_size_mb=4096, duration_s=8000.0, copy_subtitles=False)
    phases, estimated = _phases(config, {0: {}}, monkeypatch)
    assert estimated
    assert phases[-1].output_bytes == pytest.approx(4096 * 1024 ** 2 + 6 * GB, rel=0.011)


def test_unknown_duration_never_invents_a_size(tmp_path, monkeypatch):
    """HEVC brut sans durée : un débit ne donne aucune taille, celle de la source sert d'estimation."""
    source = _source(tmp_path, 1_000_000, "film.hevc")
    video = VideoEncodeSettings(codec="libx265", rate_control="abr", quality_mode=QualityMode.BITRATE, bitrate_kbps=40000)
    config = EncodeConfig(source=source, output=tmp_path / "o.mkv", video=video, copy_subtitles=False)
    phases, estimated = _phases(config, {0: {"codec_type": "video"}}, monkeypatch)
    assert estimated and max(phase.output_bytes for phase in phases) <= 1_010_000


def test_bluray_preparation_is_the_peak(tmp_path, monkeypatch):
    from core.workflows.encode.planning import storage_plan

    source = tmp_path / "BDMV" / "PLAYLIST" / "00800.mpls"
    monkeypatch.setattr(storage_plan, "is_bluray_playlist", lambda path: Path(path).suffix == ".mpls")
    monkeypatch.setattr(storage_plan, "title_for_playlist", lambda _path: SimpleNamespace(size_bytes=70 * GB))
    video = VideoEncodeSettings(codec="libx265", copy_dv=True, quality_mode=QualityMode.BITRATE, bitrate_kbps=20_000)
    config = EncodeConfig(source=source, output=tmp_path / "o.mkv", video=video, duration_s=8000.0,
                          copy_subtitles=False)
    phases, _estimated = _phases(config, {}, monkeypatch)
    assert phases[0].work_bytes == 140 * GB
    assert phases[1].work_bytes >= 70 * GB + 2 * 20 * GB  # p7.mkv gardé pendant l'encodage


def test_dated_copy_of_a_raw_stream_is_kept_until_the_end(tmp_path, monkeypatch):
    """HEVC brut à images B copié : MKV daté de la taille du flux, en plus de la sortie ; sans images B, rien."""
    source = _source(tmp_path, 60 * GB, "film.hevc")
    video = VideoEncodeSettings(codec="copy")
    config = EncodeConfig(source=source, output=tmp_path / "o.mkv", video=video, duration_s=8000.0, copy_subtitles=False)
    phases, _estimated = _phases(config, {0: {"has_b_frames": 2}}, monkeypatch)
    assert [phase.work_bytes for phase in phases] == [60 * GB, 60 * GB] and phases[-1].output_bytes >= 60 * GB
    phases, _estimated = _phases(config, {0: {"has_b_frames": 0}}, monkeypatch)
    assert phases[0].output_bytes >= 60 * GB and phases[0].work_bytes == 0


# ── Contrôle avant écriture ──────────────────────────────────────────────────
def _space(warnings: list[str] | None = None, cancelled=lambda: False) -> WriteSpace:
    return WriteSpace(cancelled=cancelled, warn=(warnings if warnings is not None else []).append)


def test_known_size_that_cannot_fit_is_refused_before_writing(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_guard, "RELEASE_WAIT_S", 0.0)
    _free(monkeypatch, [10 * GB])
    entered = False
    with pytest.raises(EncodeError, match="Espace disque insuffisant"):
        with _space().writing(tmp_path / "enc.hevc", 11 * GB):
            entered = True
    assert not entered
    with _space().writing(tmp_path / "enc.hevc", int(10.05 * GB)):  # tient peut-être : jamais refusé
        pass


def test_estimated_size_only_warns(tmp_path, monkeypatch):
    _free(monkeypatch, [10 * GB])
    warnings: list[str] = []
    with _space(warnings).writing(tmp_path / "enc.mkv", 40 * GB, estimated=True):
        pass
    assert len(warnings) == 1 and "peut-être insuffisante" in warnings[0]


def test_space_given_back_late_is_waited_for(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_guard.time, "sleep", lambda _s: None)
    _free(monkeypatch, [1 * GB, 1 * GB, 50 * GB])
    with _space().writing(tmp_path / "enc.hevc", 40 * GB):
        pass


def test_known_write_counts_running_estimates_in_its_warning(tmp_path, monkeypatch):
    _free(monkeypatch, [10 * GB])
    warnings: list[str] = []
    space = _space(warnings)
    with space.writing(tmp_path / "a.mkv", 8 * GB, estimated=True):
        assert not warnings
        with space.writing(tmp_path / "b.hevc", 6 * GB):
            assert len(warnings) == 1  # admise : l'autre taille n'est qu'estimée


def test_container_overhead_of_a_light_video_never_refuses(tmp_path, monkeypatch):
    """Annex B tiré d'un petit MKV : plus léger que lui de plus de 1 %."""
    _free(monkeypatch, [34_148])
    with _space().writing(tmp_path / "enc.hevc", 39_238):
        pass


def test_tolerance_never_admits_a_write_on_a_full_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_guard, "RELEASE_WAIT_S", 0.0)
    _free(monkeypatch, [0])
    with pytest.raises(EncodeError, match="Espace disque insuffisant"):
        with _space().writing(tmp_path / "enc.hevc", 8 * 1024 ** 2):
            pass


def test_waiting_for_space_is_cancellable(tmp_path, monkeypatch):
    _free(monkeypatch, [1 * GB])
    with pytest.raises(TaskCancelledError):
        with _space(cancelled=lambda: True).writing(tmp_path / "enc.hevc", 40 * GB):
            pass


def test_simultaneous_writes_share_the_free_space(tmp_path, monkeypatch):
    """Deux pistes en parallèle : seul ce que l'autre doit encore écrire est réservé."""
    monkeypatch.setattr(storage_guard, "RELEASE_WAIT_S", 0.0)
    _free(monkeypatch, [50 * GB])
    space, first = _space(), tmp_path / "video_1.hevc"
    with space.writing(first, 40 * GB):
        with pytest.raises(EncodeError):
            with space.writing(tmp_path / "video_2.hevc", 20 * GB):
                pass
        _source(tmp_path, 35 * GB, first.name)  # 5 Go restants
        with space.writing(tmp_path / "video_2.hevc", 20 * GB):
            pass
    with space.writing(tmp_path / "video_2.hevc", 49 * GB):  # réservation levée
        pass


def test_reservations_are_thread_safe(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_guard, "RELEASE_WAIT_S", 0.0)
    _free(monkeypatch, [30 * GB])
    space, results, gate = _space(), [], threading.Barrier(4)

    def write(rank: int) -> None:
        gate.wait()
        try:
            with space.writing(tmp_path / f"{rank}.hevc", 20 * GB):
                results.append(True)
                hold.wait(5)
        except EncodeError:
            results.append(False)
            if results.count(False) == 3:
                hold.set()

    hold = threading.Event()
    threads = [threading.Thread(target=write, args=(rank,)) for rank in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == [False, False, False, True]


# ── Volumes et disque plein ──────────────────────────────────────────────────
def test_volume_of_a_missing_folder_is_its_parent(tmp_path):
    assert volume_key(tmp_path / "pas" / "encore") == volume_key(tmp_path)


def test_btrfs_subvolumes_are_one_volume(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b c"
    a.mkdir()
    b.mkdir()
    escaped = str(b).replace(" ", "\\040")
    table = (f"1 0 0:38 / {tmp_path} rw shared:1 - ext4 /dev/sda1 rw\n"
             f"2 1 0:39 /home {a} rw shared:2 - btrfs /dev/nvme0n1p3 rw\n"
             f"3 1 0:40 /var {escaped} rw - btrfs /dev/nvme0n1p3 rw\n")
    real = Path.read_text
    monkeypatch.setattr(Path, "read_text",
                        lambda self, *args, **kw: table if str(self) == "/proc/self/mountinfo" else real(self, *args, **kw))
    assert volume_key(a) == volume_key(b) == "/dev/nvme0n1p3"
    assert volume_key(tmp_path) != volume_key(a)


@pytest.mark.parametrize("exc", [
    OSError(errno.ENOSPC, "No space left on device"),
    CommandError(["ffmpeg"], 228, "av_interleaved_write_frame(): No space left on device"),
    CommandError(["dovi_tool"], 1, "Error: No space left on device (os error 28)"),
    CommandError(["nvencc"], 1, "avout: Not enough disk space!"),
    CommandError(["dovi_tool"], 1, "Disk quota exceeded (os error 122)"),
])
def test_full_disk_gets_a_clear_error(exc, tmp_path):
    error = disk_full_error(exc, tmp_path, None)
    assert isinstance(error, EncodeError) and "Disque plein" in str(error) and str(tmp_path) in str(error)
    assert error.__cause__ is exc


def test_file_names_never_look_like_a_full_disk(tmp_path):
    error = CommandError(["ffmpeg", "-i", "/films/No Space Left on Device/a.mkv"], 254, "No such file or directory")
    assert disk_full_error(error, tmp_path) is None


def test_copied_video_of_unknown_rate_adds_to_the_audio(tmp_path, monkeypatch):
    video, sound = _source(tmp_path, 4 * GB), _source(tmp_path, GB, "son.mkv")
    config = EncodeConfig(source=video, output=tmp_path / "o.mkv", video=VideoEncodeSettings(codec="copy"), duration_s=1000.0,
                          copy_subtitles=False, audio_tracks=[AudioTrackSettings(stream_index=1, codec="copy", source_path=sound)])
    phases, estimated = _phases(config, {1: {"bit_rate": "8000000"}}, monkeypatch)
    assert estimated and phases[-1].output_bytes == pytest.approx(5 * GB, rel=0.02)


def test_other_errors_are_left_alone(tmp_path):
    assert disk_full_error(CommandError(["ffmpeg"], 1, "Invalid data (os error 2)"), tmp_path) is None
