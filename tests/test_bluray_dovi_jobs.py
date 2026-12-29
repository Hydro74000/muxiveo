from pathlib import Path
from types import SimpleNamespace

import pytest

from cli.logging import Logger
from core.bluray_dovi import BluRayDolbyVision
from core.config import AppConfig
from core.inspector import FileInfo
from core.jobs.options import CommonOptions
from core.jobs.remux_config import build_remux_config
from core.workflows.remux_bluray_dovi import bluray_dovi_video_positions
from core.workflows.remux_models import SourceInput, TrackEntry


@pytest.mark.parametrize(
    "order,edit,expected,p7",
    [
        ([0, 4], {"time_shift_ms": 250, "title": "Original EL"}, [0, 4], ()),
        ([4], {"time_shift_ms": 250}, [4], ()),
        ([0], {}, [0], ()),
        ([0], {"bluray_base_only": False}, [0], (0,)),
        (None, {}, [0], (0,)),
        (None, {"title": "Original EL"}, [0], (0,)),
        (None, {"time_shift_ms": 250}, [0, 4], ()),
        (None, {"enabled": False, "time_shift_ms": 250}, [0], (0,)),
    ],
)
def test_bluray_remux_job_preserves_physical_el(tmp_path, monkeypatch, order, edit, expected, p7):
    path = tmp_path / "00800.mpls"
    pair = BluRayDolbyVision(0, 4, 0x1011, 0x1015, "FEL", 3840, 2160, "24000/1001")
    info = FileInfo(path, "mpegts", 1, None, None, bluray_dolby_vision=pair)
    base = TrackEntry(0, "video", "HEVC", "", "", "", file_id="src0", bluray_dolby_vision=pair)
    el = TrackEntry(4, "video", "HEVC", "", "", "", file_id="src0", enabled=False)
    tracks = [base, el]
    source = SourceInput(path, 0, tracks)
    monkeypatch.setattr("core.jobs.remux_config.inspect_sources", lambda *a, **k: ([source], [info], tracks[:]))

    def selector(index):
        return {"source": 0, "type": "video", "id": index}

    job = {"kind": "exact-job", "sources": [{"path": str(path)}], "output": str(tmp_path / "out.mkv")}
    if order is not None:
        job["track_order"] = [{"selector": selector(index)} for index in order]
    if edit:
        target = 0 if "bluray_base_only" in edit else 4
        job["tracks"] = [{"selector": selector(target), **edit}]

    config = build_remux_config(job, AppConfig(), CommonOptions(), Logger())
    assert [index for _, index, _ in config.track_order] == expected
    assert bluray_dovi_video_positions(config) == p7
    if 4 in expected:
        resolved_el = next(t for t in config.sources[0].tracks if t.mkv_tid == 4)
        assert resolved_el.time_shift_ms == edit.get("time_shift_ms", 0)
        assert resolved_el.title == edit.get("title", "")


@pytest.mark.parametrize("layer,index", [("bl", 0), ("el", 4), ("rpu", 4)])
def test_layer_only_bluray_extraction_reads_the_confirmed_layers_of_a_light_pass(tmp_path, monkeypatch, layer, index):
    """Couche seule (BL, EL, RPU) d'un couple Blu-ray : lecture unique en mode léger (flux annexe B confirmés, sans P7
    combinée), sortie tirée de ces flux — jamais de lecture ``bluray:`` de la couche."""
    from core.bluray_p7 import prepare as prepare_module
    from core.jobs import extract

    path = tmp_path / "BDMV" / "PLAYLIST" / "00800.mpls"
    pair = BluRayDolbyVision(0, 4, 0x1011, 0x1015, "FEL", 3840, 2160, "24000/1001")
    info = FileInfo(path, "mpegts", 1, None, None, bluray_dolby_vision=pair)
    info.video_tracks = [SimpleNamespace(index=0, codec="hevc", dovi_profile=None)]
    plan = extract.plan_track(info, 0, layer=layer)
    assert plan.stream_index == 0 and plan.physical_layer_index == index
    calls = []

    def prepared(_source, _pair, work_dir, **kwargs):
        calls.append(kwargs)
        work_dir.mkdir()
        (work_dir / "base.hevc").write_bytes(b"BL")
        (work_dir / "enhancement.hevc").write_bytes(b"EL")
        return SimpleNamespace(path=work_dir / "base.hevc", base_hevc=work_dir / "base.hevc",
                               enhancement_hevc=work_dir / "enhancement.hevc")

    monkeypatch.setattr(prepare_module, "inspect_playlist", lambda *_a, **_k: {})
    monkeypatch.setattr(prepare_module, "prepare_bluray_playlist", prepared)
    commands = []

    def run(command, label):
        commands.append((list(command), label))
        Path(command[command.index("-o") + 1]).write_bytes(b"RPU")

    output = tmp_path / plan.default_name
    extract.extract(info, plan, output, tools=extract.ExtractTools("ffmpeg", "dovi_tool"), run=run,
                    work_root=tmp_path / "work")
    assert calls[0]["layers_only"] is True and calls[0]["retained"] == ()
    assert output.read_bytes() == {"bl": b"BL", "el": b"EL", "rpu": b"RPU"}[layer]
    if layer == "rpu":
        assert commands[0][0][:3] == ["dovi_tool", "extract-rpu", "-i"] and commands[0][0][3].endswith("enhancement.hevc")
    else:
        assert not commands
    assert not [entry for entry in (tmp_path / "work").iterdir() if entry.is_dir()]  # dossier process supprimé


@pytest.mark.parametrize("layer", ["el", "rpu"])
def test_remux_panel_extracts_from_logical_bluray_track(qt_app, tmp_path, monkeypatch, layer):
    from PySide6.QtWidgets import QFileDialog

    from core.output_commit import ExistingPolicy
    from ui.panels.remux_panel import panel as panel_module
    from ui.panels.remux_panel.panel import RemuxPanel

    path = tmp_path / "00800.mpls"
    pair = BluRayDolbyVision(0, 4, 0x1011, 0x1015, "FEL", 3840, 2160, "24000/1001")
    info = FileInfo(path, "mpegts", 1, None, None, bluray_dolby_vision=pair)
    info.video_tracks = [SimpleNamespace(index=0, codec="hevc", dovi_profile=7, dovi_el_type="FEL")]
    entry = SimpleNamespace(file_id="src0", mkv_tid=0, subtitle_edits=None)
    output = tmp_path / f"output.{layer}"
    targets = []
    panel = SimpleNamespace(
        _find_source=lambda _: SimpleNamespace(path=path, info=info),
        _can_start_auxiliary_operation=lambda: True,
        _start_extraction=lambda *args: targets.append(args),
    )
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(output), ""))
    monkeypatch.setattr(panel_module, "confirm_output", lambda *a: ExistingPolicy.from_force(False))

    assert layer in dict(RemuxPanel._extract_layers_for(panel, entry))
    RemuxPanel._on_extract_track(panel, entry, layer)
    (source, plan, actual_output, _, _), = targets
    assert source.info is info
    assert plan.layer == layer
    assert plan.physical_layer_index == pair.enhancement_index
    assert actual_output == output


def _bluray_hdr_info(tmp_path):
    from core.inspector import HDRType, VideoTrack

    path = tmp_path / "BDMV" / "PLAYLIST" / "00800.mpls"
    pair = BluRayDolbyVision(0, 4, 0x1011, 0x1015, "FEL", 3840, 2160, "24000/1001")
    track = VideoTrack(
        index=0, codec="hevc", codec_long="hevc", width=3840, height=2160, frame_rate="24000/1001", bit_depth=10,
        color_space="yuv420p10le", color_primaries="bt2020", color_transfer="smpte2084", color_matrix="bt2020nc",
        hdr_type=HDRType.DOLBY_VISION, dovi_profile=7, raw={},
    )
    info = FileInfo(path, "mpegts", 10.0, 1, None, video_tracks=[track], hdr_type=HDRType.DOLBY_VISION,
                    bluray_dolby_vision=pair)
    return info, pair


def test_hdr_inspection_reads_the_rpu_on_the_enhancement_stream(tmp_path):
    from core.hdr_inspection.inspector import DynamicInspector
    from core.hdr_inspection.snapshot import build_snapshot, separate_layers

    info, pair = _bluray_hdr_info(tmp_path)
    snapshot = build_snapshot(info, 0)
    assert snapshot.dovi is not None and snapshot.dovi.el and separate_layers(snapshot)
    inspector = DynamicInspector(ffmpeg_bin="ffmpeg", dovi_tool_bin="dovi_tool", hdr10plus_bin="hdr10plus_tool",
                                 run_cmd=lambda *_a, **_k: None, work_dir=tmp_path)
    streams = []

    def dovi(_path, stream_index, _start, _span):
        streams.append(stream_index)
        raise RuntimeError("arrêt du test")

    inspector._dovi = dovi  # type: ignore[method-assign]
    inspector.analyze(info, 0)
    assert streams == [pair.enhancement_index]


def test_fel_analyzer_refuses_separate_bluray_layers(tmp_path):
    from cli.logging import Logger
    from core.hdr_inspection.snapshot import SEPARATE_LAYERS_FEL, build_snapshot
    from core.jobs.errors import JobError
    from core.service.ops import hdr

    info, _pair = _bluray_hdr_info(tmp_path)
    report = SimpleNamespace(snapshot=build_snapshot(info, 0), dovi=SimpleNamespace(el_type="FEL"))
    from core.i18n import translate_text

    with pytest.raises(JobError) as raised:
        hdr.fel_analysis(AppConfig(), report, interval_s=60, survival=None, ffmpeg="ffmpeg", threads=1,  # type: ignore[arg-type]
                         logger=Logger())
    assert str(raised.value) == translate_text(SEPARATE_LAYERS_FEL)


@pytest.mark.parametrize("container", [False, True])
def test_logical_bluray_video_is_extracted_from_the_single_pass_artifact(tmp_path, monkeypatch, container):
    """Piste logique P7 : lecture unique complète, puis piste vidéo seule tirée de ``p7.mkv`` (Matroska contrôlé, ou
    flux HEVC) ; dossier process supprimé à la fin."""
    from core.bluray_p7 import prepare as prepare_module
    from core.jobs import extract

    path = tmp_path / "BDMV" / "PLAYLIST" / "00800.mpls"
    pair = BluRayDolbyVision(0, 4, 0x1011, 0x1015, "FEL", 3840, 2160, "24000/1001")
    info = FileInfo(path, "mpegts", 1, None, None, bluray_dolby_vision=pair)
    info.video_tracks = [SimpleNamespace(index=0, codec="hevc", dovi_profile=7, language=None)]
    plan = extract.plan_track(info, 0, container=container)
    assert plan.bluray_layers == pair and "P7" in plan.label
    # P7 composée par Muxiveo : dovi_tool introuvable n'empêche pas l'extraction (FFmpeg et FFprobe suffisent).
    with monkeypatch.context() as scoped:
        scoped.setattr(extract.shutil, "which", lambda tool: None if tool == "missing-dovi-tool" else f"/bin/{tool}")
        extract.required_tools([plan], extract.ExtractTools("ffmpeg", "missing-dovi-tool", ffprobe="ffprobe"))
    work_root = tmp_path / "work"
    calls = []

    def prepared(_source, _pair, work_dir, **kwargs):
        calls.append(kwargs)
        work_dir.mkdir()
        (work_dir / "p7.mkv").write_bytes(b"p7")
        return SimpleNamespace(path=work_dir / "p7.mkv", base_hevc=None, enhancement_hevc=None, tracks={})

    monkeypatch.setattr(prepare_module, "inspect_playlist", lambda *_a, **_k: {})
    monkeypatch.setattr(prepare_module, "prepare_bluray_playlist", prepared)
    monkeypatch.setattr(extract, "_require_p7_signal", lambda *_a: None)
    firsts = []
    monkeypatch.setattr(extract, "_require_first_instant", lambda *args: firsts.append(args))
    commands = []

    def run(command, label):
        commands.append((command, label))
        assert "bluray:" not in " ".join(command)
        Path(command[-1]).write_bytes(Path(command[command.index("-i") + 1]).read_bytes())

    output = tmp_path / ("video.mkv" if container else "video.hevc")
    extract.extract(info, plan, output, tools=extract.ExtractTools("ffmpeg", "dovi_tool"), run=run,
                    work_root=work_root)
    assert output.read_bytes() == b"p7"
    assert calls[0]["layers_only"] is False and calls[0]["retained"] == ()
    assert [label for _command, label in commands] == ["extract-p7"]
    # Matroska : repère de l'artefact conservé et premier instant contrôlé.
    assert ("-copyts" in commands[0][0]) == container and len(firsts) == int(container)
    assert not [entry for entry in work_root.iterdir() if entry.is_dir()]  # dossier process supprimé
    assert extract.plan_track(info, 0, layer="bl").bluray_layers is None


def test_cross_volume_p7_move_stops_when_cancelled(tmp_path, monkeypatch):
    from core.jobs import extract
    from core.runner import TaskCancelledError

    source, target = tmp_path / "p7.mkv", tmp_path / "out.mkv.partial"
    source.write_bytes(b"p7" * 1024)

    def other_volume(self, _target):
        raise OSError(18, "Invalid cross-device link")

    monkeypatch.setattr(Path, "replace", other_volume)
    with pytest.raises(TaskCancelledError):
        extract._move_cancellable(source, target, lambda: True)
    assert source.exists()
    extract._move_cancellable(source, target, lambda: False)
    assert target.read_bytes() == b"p7" * 1024 and not source.exists()


@pytest.mark.parametrize("note", ["", "Dolby Vision Blu-ray : playlist de plusieurs segments, reconstitution P7 non "
                                      "prise en charge ; BL et EL laissées en pistes séparées."])
def test_exact_job_asking_for_p7_is_refused_when_the_pair_is_unavailable(tmp_path, monkeypatch, note):
    from core.jobs.errors import JobError

    path = tmp_path / "00800.mpls"
    info = FileInfo(path, "mpegts", 1, None, None, bluray_dolby_vision_note=note)
    base = TrackEntry(0, "video", "HEVC", "", "", "", file_id="src0")
    el = TrackEntry(4, "video", "HEVC", "", "", "", file_id="src0")
    source = SourceInput(path, 0, [base, el])
    monkeypatch.setattr("core.jobs.remux_config.inspect_sources", lambda *a, **k: ([source], [info], [base, el]))
    job = {"kind": "exact-job", "sources": [{"path": str(path)}], "output": str(tmp_path / "out.mkv"),
           "track_order": [{"selector": {"source": 0, "type": "video", "id": 0}}],
           "tracks": [{"selector": {"source": 0, "type": "video", "id": 0}, "bluray_base_only": False}]}
    with pytest.raises(JobError, match="P7 demandée mais indisponible") as raised:
        build_remux_config(job, AppConfig(), CommonOptions(), Logger())
    assert (note or "aucune couche") in str(raised.value)
    # Vidéo non écrite (job audio seul) : aucune exigence sur sa couche d'amélioration.
    audio = TrackEntry(2, "audio", "DTS", "", "", "", file_id="src0")
    source = SourceInput(path, 0, [base, el, audio])
    monkeypatch.setattr("core.jobs.remux_config.inspect_sources",
                        lambda *a, **k: ([source], [info], [base, el, audio]))
    job["track_order"] = [{"selector": {"source": 0, "type": "audio", "id": 2}}]
    config = build_remux_config(job, AppConfig(), CommonOptions(), Logger())
    assert [stream for _, stream, _ in config.track_order] == [2]


def test_extraction_never_writes_into_the_disc_and_defaults_to_its_root(tmp_path):
    """Destination dans ``BDMV/STREAM`` : refusée, ``force`` compris ; dossier par défaut d'une playlist : racine du
    disque (jamais ``BDMV/PLAYLIST``)."""
    from core.jobs import extract
    from core.jobs.errors import JobError

    playlist = tmp_path / "disc" / "BDMV" / "PLAYLIST" / "00800.mpls"
    playlist.parent.mkdir(parents=True)
    playlist.write_bytes(b"MPLS")
    (tmp_path / "disc" / "BDMV" / "index.bdmv").write_bytes(b"x")
    (tmp_path / "disc" / "BDMV" / "STREAM").mkdir()
    assert extract.default_output_dir(playlist) == tmp_path / "disc"
    info = FileInfo(playlist, "mpegts", 1, None, None)
    plan = extract.ExtractionPlan("audio", 2, plan=None, default_name="a.ac3")
    with pytest.raises(JobError, match="Blu-ray"):
        extract.extract(info, plan, tmp_path / "disc" / "BDMV" / "STREAM" / "a.ac3",
                        tools=extract.ExtractTools("ffmpeg"), run=lambda *_a: None, force=True)


def test_p7_playlist_plans_lpcm_as_flac_and_its_physical_el_as_the_el_layer(tmp_path):
    """Playlist P7 : LPCM planifié en FLAC par la lecture unique (nom et format annoncés), flux physique de l'EL
    planifié comme la couche EL (tirée de l'artefact, jamais relu par ``bluray:``)."""
    from core.jobs import extract

    path = tmp_path / "BDMV" / "PLAYLIST" / "00800.mpls"
    pair = BluRayDolbyVision(0, 4, 0x1011, 0x1015, "FEL", 3840, 2160, "24000/1001")
    info = FileInfo(path, "mpegts", 1, None, None, bluray_dolby_vision=pair)
    info.video_tracks = [SimpleNamespace(index=0, codec="hevc", dovi_profile=7, language=None),
                         SimpleNamespace(index=4, codec="hevc", dovi_profile=None, language=None)]
    info.audio_tracks = [SimpleNamespace(index=2, codec="pcm_bluray", language="fra")]
    lpcm = extract.plan_track(info, 2)
    assert lpcm.via_pass and lpcm.default_name.endswith(".flac") and extract.needs_single_pass(lpcm)
    assert extract.plan_track(info, 2, container=True).default_name.endswith(".mka")
    el = extract.plan_track(info, 4)
    assert (el.layer, el.stream_index, el.physical_layer_index) == ("el", 4, 4) and extract.needs_single_pass(el)
    assert el.default_name.endswith(".t4.el.hevc") and el.plan is None
    el_mkv = extract.plan_track(info, 4, container=True)
    assert el_mkv.default_name.endswith(".t4.el.mkv") and el_mkv.plan.extension == ".mkv"


def test_nested_outputs_and_a_work_dir_inside_the_disc_are_refused_before_the_pass(tmp_path):
    """``sortie.mkv`` et ``sortie.mkv/audio.ac3`` dans une même demande : refus ; dossier de travail sous ``BDMV`` :
    refus avant toute préparation."""
    from core.jobs import extract
    from core.jobs.errors import JobError

    source = tmp_path / "film.mkv"
    (tmp_path / "dossier.mkv").mkdir()
    with pytest.raises(JobError, match="est un dossier"):
        extract.check_outputs([tmp_path / "dossier.mkv"], source=source, force=True)
    with pytest.raises(JobError, match="sous le fichier"):
        extract.check_outputs([tmp_path / "sortie.mkv", tmp_path / "sortie.mkv" / "audio.ac3"], source=source,
                              force=True)
    playlist = tmp_path / "disc" / "BDMV" / "PLAYLIST" / "00800.mpls"
    playlist.parent.mkdir(parents=True)
    playlist.write_bytes(b"MPLS")
    (tmp_path / "disc" / "BDMV" / "index.bdmv").write_bytes(b"x")
    pair = BluRayDolbyVision(0, 4, 0x1011, 0x1015, "FEL", 3840, 2160, "24000/1001")
    info = FileInfo(playlist, "mpegts", 1, None, None, bluray_dolby_vision=pair)
    info.video_tracks = [SimpleNamespace(index=0, codec="hevc", dovi_profile=7, language=None)]
    plan = extract.plan_track(info, 0, layer="rpu")
    with pytest.raises(JobError, match="Blu-ray"):
        extract.prepare_bluray_extraction(info, [plan], tools=extract.ExtractTools("ffmpeg"), run=lambda *_a: None,
                                          work_root=tmp_path / "disc" / "BDMV" / "STREAM", output_path=tmp_path / "x")


def test_mks_of_a_subtitle_track_without_blocks_is_written_natively(tmp_path):
    """Piste PGS sans bloc dans la playlist : le ``.mks`` FFmpeg (illisible) est remplacé par un Matroska natif qui
    garde l'en-tête de la piste et la durée de la playlist."""
    from core.jobs.extract import _require_same_blocks
    from core.matroska.ebml import ascii_element, element, string_element, uint_element
    from core.matroska.ids import (CLUSTER_ID, CODEC_ID_ID, INFO_ID, MUXING_APP_ID, SEGMENT_ID, TIMESTAMP_ID,
                                   TIMESTAMP_SCALE_ID, TRACK_ENTRY_ID, TRACK_NUMBER_ID, TRACK_TYPE_ID, TRACK_UID_ID,
                                   TRACKS_ID, WRITING_APP_ID)
    from core.matroska.reader import MatroskaReader
    from core.matroska.writer import _build_ebml_header

    info = element(INFO_ID, uint_element(TIMESTAMP_SCALE_ID, 1_000_000) + string_element(MUXING_APP_ID, "t")
                   + string_element(WRITING_APP_ID, "t"))
    track = element(TRACK_ENTRY_ID, uint_element(TRACK_NUMBER_ID, 3) + uint_element(TRACK_UID_ID, 7)
                    + uint_element(TRACK_TYPE_ID, 17) + ascii_element(CODEC_ID_ID, "S_HDMV/PGS"))
    artifact = tmp_path / "p7.mkv"
    artifact.write_bytes(_build_ebml_header() + element(SEGMENT_ID, info + element(TRACKS_ID, track)
                                                        + element(CLUSTER_ID, uint_element(TIMESTAMP_ID, 0))))
    candidate = tmp_path / "sortie.mks"
    candidate.write_bytes(b"\x1a\x45\xdf\xa3 illisible")
    _require_same_blocks(artifact, 0, candidate, duration_ms=1234.0)
    reader = MatroskaReader(candidate)
    assert [(item.codec_id, item.uid) for item in reader.tracks()] == [("S_HDMV/PGS", 7)]
    assert list(reader.blocks()) == []


def test_cancellation_survives_a_candidate_that_cannot_be_removed(tmp_path, monkeypatch):
    """Annulation pendant l'extraction, suppression du candidat refusée : l'annulation reste l'issue signalée, le
    candidat résiduel est signalé et la réservation libérée."""
    from core.jobs import extract
    from core.runner import TaskCancelledError

    source = tmp_path / "film.mkv"
    info = FileInfo(source, "matroska", 1, None, None)
    info.audio_tracks = [SimpleNamespace(index=1, codec="ac3", language="fra")]
    plan = extract.plan_track(info, 1)
    released, warnings = [], []
    original_unlink = Path.unlink

    def unlink(self, missing_ok=False):
        if self.name.endswith(".partial"):
            raise PermissionError("verrou")
        return original_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    original_release = extract.OutputReservation.release
    monkeypatch.setattr(extract.OutputReservation, "release",
                        lambda self: (released.append(True), original_release(self))[1])

    def run(command, _label):
        Path(command[-1]).write_bytes(b"x")
        raise TaskCancelledError()

    with pytest.raises(TaskCancelledError):
        extract.extract(info, plan, tmp_path / "audio.ac3", tools=extract.ExtractTools("ffmpeg"), run=run,
                        warn=warnings.append)
    assert released and warnings and "non supprimé" in warnings[0]


def test_directory_output_is_refused_before_the_pass_in_isolated_calls(tmp_path, monkeypatch):
    """Appel isolé (``force``) vers une destination qui est un dossier : refus avant toute préparation."""
    from core.bluray_p7 import prepare as prepare_module
    from core.jobs import extract
    from core.jobs.errors import JobError

    path = tmp_path / "BDMV" / "PLAYLIST" / "00800.mpls"
    pair = BluRayDolbyVision(0, 4, 0x1011, 0x1015, "FEL", 3840, 2160, "24000/1001")
    info = FileInfo(path, "mpegts", 1, None, None, bluray_dolby_vision=pair)
    info.video_tracks = [SimpleNamespace(index=0, codec="hevc", dovi_profile=7, language=None)]
    monkeypatch.setattr(prepare_module, "inspect_playlist",
                        lambda *_a, **_k: pytest.fail("passe lancée malgré une destination-dossier"))
    target = tmp_path / "sortie.rpu.bin"
    target.mkdir()
    with pytest.raises(JobError, match="est un dossier"):
        extract.extract(info, extract.plan_track(info, 0, layer="rpu"), target, tools=extract.ExtractTools("ffmpeg"),
                        run=lambda *_a: None, force=True, work_root=tmp_path / "work")
