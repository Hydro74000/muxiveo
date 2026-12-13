"""Mesure faite sur un sous-titre appliquée par les jobs (lot A3) : répliques réellement muxées.

Donneur = audio + SRT + PGS, ``sync_subtitles: none`` ; mesure (simulée) à coupes sur le SRT : le SRT est recalé
(synchro propre), le PGS garde sa position (protégé, avertissement), l'audio ne bouge pas ; en conteneur (réécriture)
comme en physique, backends natif et FFmpeg ; même cas par le chemin avec profil (donneur sans audio) ; calibration
fournie : règle historique (synchro de la source).
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.jobs.errors import JobError
from core.jobs.options import CommonOptions
from core.jobs.remux_config import build_remux_config
from core.matroska.reader import MatroskaReader
from core.workflows.remux import RemuxWorkflow
from core.workflows.workflow_store import load_workflow, save_workflow
from core.workflows.sync_calibration import SyncCalibration, SyncSegment

from ._synth import wait_task

pytestmark = [
    pytest.mark.skipif(not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")), reason="FFmpeg et ffprobe requis"),
    pytest.mark.usefixtures("qt_app"),
]

_SRT = ("1\n00:00:00,800 --> 00:00:01,600\nBonjour\n\n2\n00:00:02,200 --> 00:00:03,000\nAu revoir\n\n"
        "3\n00:00:04,000 --> 00:00:04,800\nFin\n")
#: Mesure simulée : +400 ms puis +100 ms à partir de 2 s (coupe de 300 ms).
CUTS = SyncCalibration((SyncSegment(0, 400), SyncSegment(2000, 100)))
#: Répliques attendues en sortie (début, durée) en secondes.
EXPECTED_SRT = [(1.2, 0.8), (2.4, 0.7), (4.1, 0.8)]  # 2,0–2,3 s de la source retirés par la coupe


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def _sup(sets) -> bytes:
    out = bytearray()
    for time_ms, segments in sets:
        pts = time_ms * 90
        for item in segments:
            out += b"PG" + pts.to_bytes(4, "big") + pts.to_bytes(4, "big") + item
    return bytes(out)


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    from tests._bluray_ts import erase, subtitle

    folder = tmp_path_factory.mktemp("subtitle-measurement")
    srt = folder / "donor.srt"
    srt.write_text(_SRT, encoding="utf-8")
    sup = folder / "donor.sup"
    sup.write_bytes(_sup([(600, subtitle(1)), (1200, erase())]))
    master = folder / "master.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=6", "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
            "-i", str(srt), "-map", "0:v", "-map", "1:a", "-map", "2:s", "-c:v", "ffv1", "-c:a", "flac",
            "-c:s", "srt", str(master))
    donor = folder / "donor.mkv"
    _ffmpeg("-f", "lavfi", "-i", "sine=frequency=880:duration=6", "-i", str(srt), "-copyts", "-i", str(sup),
            "-map", "0:a", "-map", "1:s", "-map", "2:s", "-c:a", "flac", "-c:s:0", "srt", "-c:s:1", "copy",
            str(donor))
    subtitles_only = folder / "donor_subs.mkv"
    # Vidéo seule (départ à 0) : aucune piste audio, la mesure automatique passe par les sous-titres.
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=6", "-i", str(srt), "-copyts", "-i", str(sup),
            "-map", "0:v", "-map", "1:s", "-map", "2:s", "-c:v", "ffv1", "-c:s:0", "srt", "-c:s:1", "copy",
            str(subtitles_only))
    master_silent = folder / "master_silent.mkv"
    # Master sans audio : la mesure automatique d'un donneur audio + SRT passe par les sous-titres.
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=6", "-i", str(srt), "-map", "0:v", "-map", "1:s",
            "-c:v", "ffv1", "-c:s", "srt", str(master_silent))
    return SimpleNamespace(master=master, donor=donor, subtitles_only=subtitles_only, master_silent=master_silent)


class _Logger:
    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    def emit(self, level: str, message: str, **_fields: object) -> None:
        self.lines.append((level, message))


def _app_config(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(tool_ffmpeg="ffmpeg", tool_ffprobe="ffprobe", tool_mediainfo="/bin/false",
                           sync_cadence_auto_apply=True, sync_cadence_audio_method="auto", sync_quick_audio_check=True,
                           output_dir=tmp_path, work_dir=tmp_path / "work", app_data_dir=tmp_path / "data",
                           ensure_work_dir=lambda: tmp_path / "work", release_group_tag_enabled=False,
                           release_group_tag="", generate_nfo=False, tmdb_api_key="", tmdb_bearer_token="",
                           ffmpeg_threads=2, sync_rewrite_enabled=True, matroska_mux_backend="auto",
                           profiles_dir=tmp_path / "profiles")


def _run(config, backend: str, tmp_path: Path) -> Path:
    config.mux_backend = backend
    config.output = tmp_path / f"out-{backend}-{config.sync_mode}.mkv"
    config.work_dir = tmp_path / "work"
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=True)
    state = wait_task(workflow.run(config), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    return config.output


def _cues(path: Path, codec: str) -> list[tuple[float, float]]:
    """Répliques de la **dernière** piste ``codec`` (celle du donneur, après celle du master)."""
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)],
                                      check=True, capture_output=True, text=True).stdout)
    index = [stream["index"] for stream in probe["streams"] if stream.get("codec_name") == codec][-1]
    packets = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", str(index), "-show_entries", "packet=pts_time,duration_time",
         "-of", "json", str(path)], check=True, capture_output=True, text=True).stdout)["packets"]
    return [(round(float(item["pts_time"]), 3), round(float(item.get("duration_time") or 0), 3)) for item in packets]


def _pgs_shown(path: Path, times_ms: tuple[int, ...]) -> list[bool]:
    from core.bluray_p7.pgs import Chronology, split_segments

    reader = MatroskaReader(path)
    number = next(track.number for track in reader.tracks() if track.codec_id == "S_HDMV/PGS")
    built = Chronology()
    for block in reader.blocks(track_numbers={number}):
        built.add(block.timestamp_ms, split_segments(block.payload), block.duration_ms)
    changes = built.finish()
    shown = []
    for time in times_ms:
        current = [change for change in changes if change.time <= time]
        shown.append(bool(current) and not current[-1].empty)
    return shown


def _audio_starts(path: Path) -> list[float]:
    """Attaque du signal de chaque piste audio de la sortie (s), sur la chronologie de lecture (départ tardif et
    silence inséré par la préparation physique compris) : premier échantillon audible, pas premier horodatage."""
    from array import array

    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)],
                                      check=True, capture_output=True, text=True).stdout)
    count = sum(stream.get("codec_type") == "audio" for stream in probe["streams"])
    starts = []
    for index in range(count):
        raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", f"0:a:{index}",
                              "-af", "aresample=async=1:first_pts=0", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"],
                             check=True, capture_output=True).stdout
        samples = array("h")
        samples.frombytes(raw)
        first = next(position for position, value in enumerate(samples) if abs(value) > 1000)
        starts.append(round(first / 8000, 2))
    return starts


def _assert_output(path: Path) -> None:
    assert _cues(path, "subrip") == EXPECTED_SRT
    assert _pgs_shown(path, (599, 600, 1199, 1200)) == [False, True, True, False]  # position conservée
    assert all(start == 0.0 for start in _audio_starts(path))  # audio jamais déplacé par la mesure


@pytest.mark.parametrize("sync_mode", ["container", "physical"])
@pytest.mark.parametrize("backend", ["native", "ffmpeg"])
def test_job_measured_on_subtitle_moves_text_subtitles_only(media, tmp_path, monkeypatch, sync_mode, backend):
    monkeypatch.setattr("core.jobs.source_sync.measure_pair", lambda *a, **k: CUTS)
    logger = _Logger()
    job = {"version": 1, "output": str(tmp_path / "out.mkv"), "sync_subtitles": "none", "sync_mode": sync_mode,
           "sources": [{"path": str(media.master)},
                       {"path": str(media.donor), "sync": {"reference": 0, "type": "subtitle", "track": "s:0"}}]}
    config = build_remux_config(job, _app_config(tmp_path), CommonOptions(mediainfo="/bin/false"),  # type: ignore[arg-type]
                                logger)  # type: ignore[arg-type]
    audio, srt, pgs = config.sources[1].tracks
    assert config.sync_mode == sync_mode and "1" not in config.sync_calibrations
    assert audio.time_shift_ms == 0 and audio.sync_calibration is None and not audio.sync_own
    assert srt.sync_own == "user" and pgs.sync_own == "protected"
    assert any(level == "warning" and "non recalé" in message for level, message in logger.lines)
    _assert_output(_run(config, backend, tmp_path))


@pytest.mark.parametrize("sync_mode", ["container", "physical"])
@pytest.mark.parametrize("backend", ["native", "ffmpeg"])
def test_profile_auto_sync_measured_on_subtitle(media, tmp_path, monkeypatch, sync_mode, backend):
    from core.jobs.profile import build_profile_remux_config

    monkeypatch.setattr("core.jobs.dynamic_sync.measure_pair", lambda *a, **k: CUTS)
    profile = {"version": 1, "kind": "decision-profile", "name": "Mesure", "rules": []}
    # Master sans audio, donneur audio + SRT + PGS : mesure sur le SRT, audio du donneur contrôlé en sortie.
    config, _report = build_profile_remux_config(
        profile, cli_inputs=[str(media.master_silent), str(media.donor)], cli_output=str(tmp_path / "out.mkv"),
        config=_app_config(tmp_path), options=CommonOptions(mediainfo="/bin/false", auto_sync=True,  # type: ignore[arg-type]
                                                            sync_subtitles="none", sync_mode=sync_mode),
        logger=_Logger(),  # type: ignore[arg-type]
    )
    audio, srt, pgs = config.sources[1].tracks
    assert srt.sync_own == "user" and pgs.sync_own == "protected" and not config.sync_calibrations
    assert not audio.sync_own and audio.time_shift_ms == 0
    output = _run(config, backend, tmp_path)
    _assert_output(output)
    assert _audio_starts(output) == [0.0]  # audio du donneur (seul audio de la sortie) non déplacé


def test_profile_subtitle_measurement_keeps_other_source_calibrations(media, tmp_path, monkeypatch):
    """Chemin avec profil : une mesure faite sur un sous-titre de la source 1 garde la calibration de la source 2."""
    from core.jobs.profile import build_profile_remux_config

    monkeypatch.setattr("core.jobs.dynamic_sync.measure_pair", lambda *a, **k: CUTS)
    profile = {"version": 1, "kind": "decision-profile", "name": "Mesure", "rules": []}
    kept = SyncCalibration.linear(500).to_dict()
    config, _report = build_profile_remux_config(
        profile, cli_inputs=[str(media.master), str(media.subtitles_only), str(media.donor)],
        cli_output=str(tmp_path / "out.mkv"), config=_app_config(tmp_path),  # type: ignore[arg-type]
        options=CommonOptions(mediainfo="/bin/false", auto_sync=True, sync_subtitles="none",
                              sync_mode="physical"),
        logger=_Logger(), metadata_job={"sync_calibrations": {"2": kept}},  # type: ignore[arg-type]
    )
    assert config.sync_calibrations == {"2": kept} and config.sources[1].tracks[1].sync_own == "user"


def test_hybrid_own_zero_exported_as_full_job_reimported_then_source_moved(media, tmp_path):
    """Hybrid : synchro propre à 0 ms d'un SRT dont la source est aussi à 0 ms, exportée par le job exact complet
    (comme « Sauvegarder les workflows »), réimportée par le constructeur de jobs, source déplacée ensuite : le SRT
    reste à sa position, l'audio du donneur suit (sortie muxée)."""
    from core.profiles.selectors import remux_config_to_exact_job
    from core.workflows.hybrid_matrix import store_plan_calibration, store_plan_track_calibration

    # Conteneur : le décalage de l'audio se lit dans ses horodatages (en physique, silence inséré dès 0).
    job = {"version": 1, "output": str(tmp_path / "out.mkv"), "sync_subtitles": "mirror", "sync_mode": "container",
           "sources": [{"path": str(media.master)}, {"path": str(media.donor)}]}
    config = build_remux_config(job, _app_config(tmp_path), CommonOptions(mediainfo="/bin/false"),  # type: ignore[arg-type]
                                _Logger())  # type: ignore[arg-type]
    store_plan_track_calibration(config, 1, config.sources[1].tracks[1], SyncCalibration.linear(0))
    exported = tmp_path / "episode.exact-job.json"
    exported.write_text(json.dumps(remux_config_to_exact_job(config)), encoding="utf-8")
    reimported = build_remux_config(json.loads(exported.read_text(encoding="utf-8")), _app_config(tmp_path),  # type: ignore[arg-type]
                                    CommonOptions(mediainfo="/bin/false"), _Logger())  # type: ignore[arg-type]
    audio, srt, _pgs = reimported.sources[1].tracks
    assert srt.sync_own == "user" and srt.sync_calibration == SyncCalibration.linear(0).to_dict()
    store_plan_calibration(reimported, 1, SyncCalibration.linear(700))
    assert audio.time_shift_ms == 700 and srt.time_shift_ms == 0
    output = _run(reimported, "native", tmp_path)
    assert _cues(output, "subrip") == [(0.8, 0.8), (2.2, 0.8), (4.0, 0.8)]  # SRT du donneur inchangé
    assert _audio_starts(output) == [0.0, 0.7]  # master, donneur recalé


def test_given_calibration_keeps_the_donor_rule(media, tmp_path):
    job = {"version": 1, "output": str(tmp_path / "out.mkv"), "sync_subtitles": "none", "sync_mode": "physical",
           "sources": [{"path": str(media.master)},
                       {"path": str(media.donor), "sync": {"reference": 0, "type": "subtitle",
                                                           "calibration": CUTS.to_dict()}}]}
    config = build_remux_config(job, _app_config(tmp_path), CommonOptions(mediainfo="/bin/false"),  # type: ignore[arg-type]
                                _Logger())  # type: ignore[arg-type]
    audio, srt, pgs = config.sources[1].tracks
    # Fournie : synchro de la source (audio), sous-titres hors miroir inchangés, aucune synchro propre.
    assert SyncCalibration.from_dict(config.sync_calibrations["1"]).segments == CUTS.segments
    assert not srt.sync_own and not pgs.sync_own and srt.sync_calibration is None
    output = _run(config, "native", tmp_path)
    assert _cues(output, "subrip") == [(0.8, 0.8), (2.2, 0.8), (4.0, 0.8)]
    with pytest.raises(JobError, match="coupures"):
        build_remux_config({**job, "sync_mode": "container"}, _app_config(tmp_path),  # type: ignore[arg-type]
                           CommonOptions(mediainfo="/bin/false"), _Logger())  # type: ignore[arg-type]


@pytest.mark.parametrize("omit_audio", [False, True])
def test_protected_bitmap_follows_the_mapped_audio_mirror(media, tmp_path, monkeypatch, omit_audio):
    """Physique, miroir, audio du donneur à +300 ms sans calibration de source : le PGS (miroir) sort à +300 ms ;
    la mesure SRT à coupes le protège à cette position. Ordre du job sans l'audio : pas de miroir, PGS gardé à 0."""
    from core.workflows.physical_sync import preparation_commands

    monkeypatch.setattr("core.jobs.source_sync.measure_pair", lambda *a, **k: CUTS)
    job = {"version": 1, "output": str(tmp_path / "out.mkv"), "sync_subtitles": "mirror", "sync_mode": "physical",
           "sources": [{"path": str(media.master)},
                       {"path": str(media.donor), "sync": {"reference": 0, "type": "subtitle", "track": "s:0"}}],
           "tracks": [{"selector": {"source": 1, "type": "audio", "id": 0}, "time_shift_ms": 300}]}
    if omit_audio:
        job["track_order"] = [{"source": 0, "id": 0}, {"source": 0, "id": 1}, {"source": 1, "id": 1},
                              {"source": 1, "id": 2}]
    config = build_remux_config(job, _app_config(tmp_path), CommonOptions(mediainfo="/bin/false"),  # type: ignore[arg-type]
                                _Logger())  # type: ignore[arg-type]
    audio, srt, pgs = config.sources[1].tracks
    expected = 0 if omit_audio else 300
    assert audio.time_shift_ms == 300 and srt.sync_own == "user"
    assert pgs.sync_own == "protected"
    assert SyncCalibration.from_dict(pgs.sync_calibration) == SyncCalibration.linear(expected)
    kept: dict = {}
    preparation_commands(config, tmp_path, "ffmpeg", native=True, kept_offsets=kept)
    assert kept.get((1, pgs.entry_id), 0) == expected


def test_auto_sync_never_blocks_a_track_level_sync_of_the_same_job(media, tmp_path, monkeypatch):
    """`--auto-sync` (master sans audio : mesure sur le SRT, marqué `user`) puis `tracks[].sync` sur ce SRT : la
    mesure de piste s'applique (seules les synchros `user` reçues avec le job la bloquent)."""
    monkeypatch.setattr("core.jobs.dynamic_sync.measure_pair", lambda *a, **k: SyncCalibration.linear(300))
    monkeypatch.setattr("core.jobs.source_sync.measure_pair", lambda *a, **k: SyncCalibration.linear(700))
    job = {"version": 1, "output": str(tmp_path / "out.mkv"), "sync_subtitles": "mirror",
           "sources": [{"path": str(media.master_silent)}, {"path": str(media.donor)}],
           "tracks": [{"selector": {"source": 1, "type": "subtitle", "id": 1},
                       "sync": {"reference": 0, "type": "subtitle"}}]}
    config = build_remux_config(job, _app_config(tmp_path), CommonOptions(mediainfo="/bin/false",  # type: ignore[arg-type]
                                                                         auto_sync=True), _Logger())  # type: ignore[arg-type]
    _audio, srt, _pgs = config.sources[1].tracks
    assert srt.sync_own == "user" and srt.time_shift_ms == 700


# ── Panneau Conteneur (lot A4) : lien de mesure sous-titre sauvegardé, coupe sur la référence, remux réel ──────────


@pytest.fixture(scope="module")
def panel_media(tmp_path_factory):
    from tests._bluray_ts import erase, subtitle

    folder = tmp_path_factory.mktemp("subtitle-link-panel")
    srt = folder / "cues.srt"
    srt.write_text(_SRT, encoding="utf-8")
    sup = folder / "cues.sup"
    sup.write_bytes(_sup([(600, subtitle(1)), (1200, erase())]))
    files = {}
    for name, frequency in (("A", 440), ("B", 660), ("C", 880)):
        path = folder / f"{name}.mkv"
        inputs = ["-f", "lavfi", "-i", "color=s=64x64:r=25:d=8", "-f", "lavfi",
                  "-i", f"sine=frequency={frequency}:duration=8", "-i", str(srt)]
        maps = ["-map", "0:v", "-map", "1:a", "-map", "2:s"]
        codecs = ["-c:v", "ffv1", "-c:a", "ac3", "-c:s:0", "srt"]
        if name == "B":
            inputs += ["-copyts", "-i", str(sup)]
            maps += ["-map", "3:s"]
            codecs += ["-c:s:1", "copy"]
        _ffmpeg(*inputs, *maps, *codecs, str(path))
        files[name] = path
    return files


@pytest.mark.parametrize("backend", ["native", "ffmpeg"])
def test_panel_subtitle_link_saved_then_cut_reference_keeps_the_pgs_in_the_muxed_output(panel_media, tmp_path,
                                                                                         qt_app, backend):
    """Mesure SRT constante en miroir (+600 ms) d'une source avec PGS, session sauvegardée puis rouverte, coupe
    ajoutée à la référence : aperçu et remux réel sans refus, PGS affiché à sa position (+600 ms) dans la sortie."""
    from core.config import AppConfig
    from core.workflows.sync_ownership import output_position, position_config
    from tests.test_remux import _COLOR_A, _audio, _file_info, _subtitle, _track, _video
    from ui.panels.remux_panel import RemuxPanel, SourceFile
    from ui.panels.remux_panel.functions import workflow as panel_workflow

    panel = RemuxPanel(AppConfig())
    try:
        tracks: dict[str, list] = {}
        for name, path in panel_media.items():
            entries = [_track(1, "audio", codec="AC3", file_id=name), _track(2, "subtitle", codec="SRT", file_id=name)]
            entries[0].orig_codec, entries[1].orig_codec = "ac3", "subrip"
            subs = [_subtitle(index=2)]
            if name == "A":
                video = _track(0, "video", codec="FFV1", file_id=name)
                video.orig_codec = "ffv1"
                entries.insert(0, video)
            if name == "B":
                pgs = _track(3, "subtitle", codec="PGS", file_id=name)
                pgs.orig_codec = "hdmv_pgs_subtitle"
                entries.append(pgs)
                subs.append(_subtitle(index=3, codec="hdmv_pgs_subtitle"))
            info = _file_info(path=path, videos=[_video(index=0, codec="ffv1", frame_rate="25")],
                              audios=[_audio(index=1, codec="ac3", channels=1)], subs=subs)
            info.duration_s, info.size_bytes = 8.0, path.stat().st_size
            panel._source_files.append(SourceFile(id=name, path=path, color=_COLOR_A, info=info, tracks=entries))
            panel._source_names[name] = path.name
            panel._source_colors[name] = _COLOR_A
            panel._track_table.append_tracks(_COLOR_A, entries)
            tracks[name] = [entry for entry in entries if entry.track_type != "video"]
        output = tmp_path / f"out-{backend}.mkv"
        panel._output_edit.setText(str(output))
        _audio_b, srt_b, pgs_b = tracks["B"]
        panel._on_subtitle_sync_done(srt_b.entry_id, tracks["A"][1].entry_id, 600, 0.97, None)
        infos = [source.info for source in panel._source_files]
        # Session écrite sur disque puis rouverte dans un panneau neuf, comme « Charger un workflow… » (inspection
        # des sources remplacée par les mêmes FileInfo).
        session_path = tmp_path / "session.json"
        save_workflow(session_path, panel_workflow._session_job(panel))
    finally:
        panel.close()
    panel = RemuxPanel(AppConfig())
    try:
        job = load_workflow(session_path)
        loaded = build_remux_config(job, panel._config, CommonOptions(), _Logger())
        panel_workflow.restore(panel, loaded, infos, job["_muxiveo_session"])
        paths = {source.id: source.path.name for source in panel._source_files}

        def current(name: str, tid: int):
            return next(track for track in panel._track_table.current_tracks()
                        if paths[track.file_id] == f"{name}.mkv" and int(track.mkv_tid) == tid)

        assert panel._sync_links[current("B", 2).file_id].measured_kind == "subtitle"
        # Coupe de 1 s à 3 s sur la référence (A, recalée sur C) : la source B redevient complexe.
        cuts = SyncCalibration((SyncSegment(0, 0), SyncSegment(3000, -1000)))
        panel._on_audio_sync_done(current("A", 1).entry_id, current("C", 1).entry_id, 0, 0.95, cuts)
        pgs_b = current("B", 3)
        assert pgs_b.sync_own == "protected"
        config = panel.collect_config()
        config.mux_backend = backend
        config.output = output
        config.work_dir = tmp_path / "work"
        remux = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=True)
        assert remux.preview_command(config)  # aperçu
        plan = remux.compile_plan(config)
        assert remux.validate(config, plan=plan) == []
        index = next(i for i, source in enumerate(config.sources)
                     if any(track.entry_id == pgs_b.entry_id for track in source.tracks))
        exported = next(track for track in config.sources[index].tracks if track.entry_id == pgs_b.entry_id)
        assert output_position(position_config(config), exported, index) == SyncCalibration.linear(600)
        state = wait_task(remux.run(config), timeout=180.0)
        assert state["failed"] is None, state["failed"]
    finally:
        panel.close()
    # Source : affiché de 600 à 1 200 ms ; sortie : de 1 200 à 1 800 ms.
    assert _pgs_shown(output, (900, 1500, 2100)) == [False, True, False]
