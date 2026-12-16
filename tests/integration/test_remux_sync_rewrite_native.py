"""Synchro réécrite (mode container) assemblée en natif : même résultat que le backend FFmpeg."""
from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from core.inspector import FileInspector
from core.matroska.reader import MatroskaReader
from core.matroska.validation import interleave_warnings, scan_interleave
from core.workflows.remux import RemuxWorkflow
from core.workflows.remux_models import RemuxConfig, SourceInput, tracks_from_file_info
from core.workflows.remux_sync_rewrite import (
    SyncRewriteSettings,
    ffmpeg_input_origin,
    plan_sync_rewrites,
    probe_origin_payload,
)
from core.workflows.remux_mapping import resolve_mapped_tracks
from core.workflows.sync_calibration import SyncCalibration

from ._synth import wait_task

pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                       reason="ffmpeg/ffprobe requis"),
    pytest.mark.usefixtures("qt_app"),
]

_SRT = """1
00:00:00,800 --> 00:00:01,600
Bonjour

2
00:00:02,200 --> 00:00:03,000
Au revoir
"""


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def _video_source(path: Path) -> Path:
    """Vidéo FFV1 + audio AC-3 démarrant à 0,5 s (repère acoustique)."""
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=4",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=3",
            "-af", "adelay=500:all=1", "-c:v", "ffv1", "-c:a", "ac3", "-shortest", str(path))
    return path


def _foreign_source(path: Path, *, audio_codec: str = "eac3", channels: int = 2) -> Path:
    """Audio d'une autre source + sous-titres texte."""
    srt = path.with_suffix(".srt")
    srt.write_text(_SRT, encoding="utf-8")
    layout = "7.1" if channels == 8 else "stereo"
    _ffmpeg("-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000:duration=3.5",
            "-i", str(srt), "-af", f"adelay=300:all=1,aformat=channel_layouts={layout}",
            "-map", "0:a", "-map", "1:s", "-c:a", audio_codec, "-c:s", "srt", str(path))
    return path


def _config(tmp_path: Path, output: Path, *, backend: str, offset_ms: int = 700,
            calibration: SyncCalibration | None = None, foreign: Path | None = None,
            audio_variant: str | None = None) -> RemuxConfig:
    video = _video_source(tmp_path / "video.mkv") if not (tmp_path / "video.mkv").exists() else tmp_path / "video.mkv"
    foreign = foreign or (tmp_path / "foreign.mkv")
    if not foreign.exists():
        _foreign_source(foreign)
    sources: list[SourceInput] = []
    order: list[tuple[int, int, str]] = []
    for index, path in enumerate((video, foreign)):
        tracks = tracks_from_file_info(FileInspector().inspect(path), file_id=f"src-{index}")
        if index == 1:
            tracks = [
                replace(track, time_shift_ms=offset_ms) if track.track_type in ("audio", "subtitle") else track
                for track in tracks
            ]
            if audio_variant is not None:
                tracks = [
                    replace(track, orig_codec=track.codec, codec=audio_variant) if track.track_type == "audio" else track
                    for track in tracks
                ]
        sources.append(SourceInput(path=path, file_index=index, tracks=tracks))
        order.extend((index, track.mkv_tid, track.entry_id) for track in tracks)
    calibrations = {"1": calibration.to_dict()} if calibration is not None else {}
    return RemuxConfig(sources=sources, output=output, track_order=order, keep_chapters=False,
                       mux_backend=backend, work_dir=tmp_path / "work", sync_calibrations=calibrations)


def _run(config: RemuxConfig, *, logs: list[str] | None = None) -> Path:
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=True)
    if logs is not None:
        workflow.log_message.connect(lambda level, message: logs.append(f"{level} {message}"))
    state = wait_task(workflow.run(config), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    return config.output


def _blocks(path: Path) -> list[list[tuple[int, bytes]]]:
    reader = MatroskaReader(path)
    per_track: dict[int, list[tuple[int, bytes]]] = {track.number: [] for track in reader.tracks()}
    for block in reader.blocks(first_lace_only=True):
        timestamp = block.timestamp_ns if block.timestamp_ns is not None else block.timestamp_ms * 1_000_000
        per_track[block.track_number].append((round(timestamp / 1_000_000), block.payload))
    return [per_track[number] for number in sorted(per_track)]


def _assert_same_media(native: Path, ffmpeg: Path) -> None:
    native_tracks, ffmpeg_tracks = _blocks(native), _blocks(ffmpeg)
    assert len(native_tracks) == len(ffmpeg_tracks)
    for position, (ours, theirs) in enumerate(zip(native_tracks, ffmpeg_tracks), start=1):
        assert len(ours) == len(theirs), f"piste {position} : {len(ours)} blocs contre {len(theirs)}"
        assert [payload for _ts, payload in ours] == [payload for _ts, payload in theirs], f"piste {position}"
        drift = max((abs(a - b) for (a, _p), (b, _q) in zip(ours, theirs)), default=0)
        assert drift <= 1, f"piste {position} : horodatages à {drift} ms de la sortie FFmpeg"
    # Sortie native : entrelacement exact (la référence FFmpeg peut ne pas l'être).
    assert interleave_warnings(scan_interleave(native)) == []


@pytest.mark.parametrize("offset_ms", [700, -400])
def test_rewritten_foreign_tracks_match_the_ffmpeg_backend(tmp_path: Path, offset_ms: int) -> None:
    logs: list[str] = []
    native = _run(_config(tmp_path, tmp_path / "native.mkv", backend="auto", offset_ms=offset_ms), logs=logs)
    assert any("selected=native" in line for line in logs), logs
    ffmpeg = _run(_config(tmp_path, tmp_path / "ffmpeg.mkv", backend="ffmpeg", offset_ms=offset_ms))
    _assert_same_media(native, ffmpeg)


def test_multi_segment_calibration_matches_the_ffmpeg_backend(tmp_path: Path) -> None:
    calibration = SyncCalibration.from_dict({
        "version": 1,
        "segments": [
            {"start_ms": 0, "end_ms": 1500, "shift_ms": 200},
            {"start_ms": 1500, "end_ms": None, "shift_ms": 600},
        ],
    })
    native = _run(_config(tmp_path, tmp_path / "native.mkv", backend="native", offset_ms=0, calibration=calibration))
    ffmpeg = _run(_config(tmp_path, tmp_path / "ffmpeg.mkv", backend="ffmpeg", offset_ms=0, calibration=calibration))
    _assert_same_media(native, ffmpeg)


def test_variant_of_a_rewritten_track_is_encoded_once(tmp_path: Path) -> None:
    """E-AC-3 → AC-3 décalé : la réécriture produit la variante, aucune seconde perte (deux backends)."""
    logs: list[str] = []
    native = _run(_config(tmp_path, tmp_path / "native.mkv", backend="native", audio_variant="AC3"), logs=logs)
    ffmpeg_logs: list[str] = []
    ffmpeg = _run(_config(tmp_path, tmp_path / "ffmpeg.mkv", backend="ffmpeg", audio_variant="AC3"), logs=ffmpeg_logs)
    _assert_same_media(native, ffmpeg)
    final = next(line for line in ffmpeg_logs if "ffmpeg-remux" in line or ("$ " in line and "-f matroska" in line
                                                                            and ".partial" in line))
    assert "-c:a:1 ac3" not in final  # piste déjà au contrat : copiée
    assert [track.codec_id for track in MatroskaReader(native).tracks()].count("A_AC3") == 2


def test_rewrite_intents_follow_the_ffmpeg_rules(tmp_path: Path) -> None:
    config = _config(tmp_path, tmp_path / "out.mkv", backend="native")
    mapped = resolve_mapped_tracks(config)
    _tracks, intents = plan_sync_rewrites(config, mapped, SyncRewriteSettings(enabled=True))
    assert [intent.mapped_track.track.track_type for intent in intents] == ["audio", "subtitle"]
    assert all(not intent.required for intent in intents)
    # Mode « offset » forcé : décalage conteneur, aucune intention.
    forced = replace(config, sources=[
        replace(source, tracks=[replace(track, sync_rewrite_mode="offset") for track in source.tracks])
        for source in config.sources
    ])
    assert plan_sync_rewrites(forced, resolve_mapped_tracks(forced), SyncRewriteSettings(enabled=True))[1] == []
    # Réécriture désactivée : aucune intention, décalage conteneur.
    assert plan_sync_rewrites(config, mapped, SyncRewriteSettings(enabled=False))[1] == []


def test_preview_describes_the_rewrites(tmp_path: Path) -> None:
    config = _config(tmp_path, tmp_path / "out.mkv", backend="auto")
    plan = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=True).compile_plan(config)
    assert plan.selected_backend == "native"
    actions = [action for action in plan.preparation_actions if action.kind == "sync_rewrite"]
    assert len(actions) == 2 and all("après sonde" in action.description for action in actions)
    assert "ffmpeg" in plan.required_tools


def test_ffmpeg_input_origin_matches_real_ffmpeg_on_partial_ts(tmp_path: Path) -> None:
    """Format à discontinuités : FFmpeg retire l'origine des flux retenus, pas celle du format."""
    ts = tmp_path / "late_audio.ts"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=3", "-f", "lavfi", "-i",
            "sine=frequency=440:sample_rate=48000:duration=2", "-filter:a", "adelay=1000:all=1",
            "-c:v", "mpeg2video", "-c:a", "mp2", "-output_ts_offset", "600", str(ts))
    payload = probe_origin_payload(ts, "ffprobe")
    audio_start = next(float(stream["start_time"]) for stream in payload["streams"] if stream["index"] == 1)
    assert ffmpeg_input_origin(payload, [1]) == pytest.approx(audio_start)
    assert ffmpeg_input_origin(payload, []) == pytest.approx(float(payload["format"]["start_time"]))
    # Oracle : muxage FFmpeg réel du seul flux audio, premier PTS en sortie = PTS source − Δ.
    out = tmp_path / "audio.mkv"
    _ffmpeg("-i", str(ts), "-map", "0:1", "-c", "copy", "-t", "1", str(out))
    first = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "packet=pts_time", "-read_intervals", "%+#1",
         "-of", "json", str(out)], capture_output=True, text=True, check=True,
    ).stdout)["packets"][0]
    assert float(first["pts_time"]) == pytest.approx(0.0, abs=0.002)
    matroska = probe_origin_payload(out, "ffprobe")
    assert ffmpeg_input_origin(matroska, [0]) == pytest.approx(float(matroska["format"]["start_time"]))


def _foreign_mp4(path: Path) -> Path:
    """MP4 (AAC à liste d'édition, mov_text) : piste étrangère lue en flux par le natif."""
    srt = path.with_suffix(".srt")
    srt.write_text(_SRT, encoding="utf-8")
    _ffmpeg("-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000:duration=3.5", "-i", str(srt),
            "-map", "0:a", "-map", "1:s", "-c:a", "aac", "-c:s", "mov_text", str(path))
    return path


def _foreign_ts(path: Path) -> Path:
    """TS à origine 600 s, deux audios dont un seul réécrit : source canonicalisée, origine mesurée."""
    _ffmpeg("-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000:duration=3.5",
            "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=48000:duration=3.5",
            "-filter:a:1", "adelay=400:all=1",
            "-map", "0:a", "-map", "1:a", "-c:a", "ac3", "-output_ts_offset", "600", str(path))
    return path


def test_streamed_mp4_foreign_track_matches_the_ffmpeg_backend(tmp_path: Path) -> None:
    foreign = _foreign_mp4(tmp_path / "foreign.mp4")
    native = _run(_config(tmp_path, tmp_path / "native.mkv", backend="native", foreign=foreign))
    ffmpeg = _run(_config(tmp_path, tmp_path / "ffmpeg.mkv", backend="ffmpeg", foreign=foreign))
    _assert_same_media(native, ffmpeg)


def test_canonicalized_ts_foreign_track_matches_the_ffmpeg_backend(tmp_path: Path) -> None:
    foreign = _foreign_ts(tmp_path / "foreign.ts")

    def one_rewritten(config: RemuxConfig) -> RemuxConfig:
        # Seul le premier audio du TS est décalé (le second garde une route native).
        sources = list(config.sources)
        tracks = [replace(track, time_shift_ms=700 if position == 0 else 0)
                  for position, track in enumerate(sources[1].tracks)]
        sources[1] = replace(sources[1], tracks=tracks)
        return replace(config, sources=sources)

    native = _run(one_rewritten(_config(tmp_path, tmp_path / "native.mkv", backend="native", foreign=foreign)))
    ffmpeg = _run(one_rewritten(_config(tmp_path, tmp_path / "ffmpeg.mkv", backend="ffmpeg", foreign=foreign)))
    _assert_same_media(native, ffmpeg)


def test_subtitle_emptied_by_the_rewrite_keeps_its_track(tmp_path: Path) -> None:
    """Tous les événements avant zéro : piste conservée, vide, TrackEntry de l'origine (natif seul)."""
    config = _config(tmp_path, tmp_path / "native.mkv", backend="native", offset_ms=-400)
    sources = list(config.sources)
    sources[1] = replace(sources[1], tracks=[
        replace(track, time_shift_ms=-5000) if track.track_type == "subtitle" else track
        for track in sources[1].tracks
    ])
    output = _run(replace(config, sources=sources))
    reader = MatroskaReader(output)
    subtitle = next(track for track in reader.tracks() if track.track_type == 17)
    assert subtitle.codec_id == "S_TEXT/UTF8"
    assert not [block for block in reader.blocks() if block.track_number == subtitle.number]


def _first_ms(path: Path, track_position: int) -> list[int]:
    return [timestamp for timestamp, _payload in _blocks(path)[track_position]]


def test_source_left_without_direct_route_is_placed_like_ffmpeg(tmp_path: Path) -> None:
    """MKV à origine 5 s : une piste réécrite, l'autre devenue variante → plus aucune route directe."""
    foreign = tmp_path / "late.mkv"
    _ffmpeg("-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000:duration=3",
            "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=48000:duration=3",
            "-map", "0:a", "-map", "1:a", "-c:a", "eac3", "-output_ts_offset", "5", str(foreign))

    def layout(config: RemuxConfig) -> RemuxConfig:
        sources = list(config.sources)
        tracks = list(sources[1].tracks)
        tracks[0] = replace(tracks[0], time_shift_ms=700)
        tracks[1] = replace(tracks[1], time_shift_ms=0, orig_codec=tracks[1].codec, codec="AC3")
        sources[1] = replace(sources[1], tracks=tracks)
        return replace(config, sources=sources)

    native = _run(layout(_config(tmp_path, tmp_path / "native.mkv", backend="native", foreign=foreign)))
    ffmpeg = _run(layout(_config(tmp_path, tmp_path / "ffmpeg.mkv", backend="ffmpeg", foreign=foreign)))
    # Piste réécrite (3e piste de sortie) : même placement que FFmpeg.
    ours, theirs = _first_ms(native, 2), _first_ms(ffmpeg, 2)
    assert len(ours) == len(theirs)
    assert max(abs(a - b) for a, b in zip(ours, theirs)) <= 1


def test_external_srt_rewritten_and_emptied(tmp_path: Path) -> None:
    """SRT externe (aucune origine sondable) : réécrit, puis vidé, sans échec du natif."""
    srt = tmp_path / "external.srt"
    srt.write_text(_SRT, encoding="utf-8")
    video = _video_source(tmp_path / "video.mkv")
    for shift, expected_blocks in ((700, 2), (-9000, 0)):
        sources = []
        order = []
        for index, path in enumerate((video, srt)):
            tracks = tracks_from_file_info(FileInspector().inspect(path), file_id=f"s{index}")
            if index == 1:
                tracks = [replace(track, time_shift_ms=shift) for track in tracks]
            sources.append(SourceInput(path=path, file_index=index, tracks=tracks))
            order.extend((index, track.mkv_tid, track.entry_id) for track in tracks)
        output = tmp_path / f"srt_{shift}.mkv"
        _run(RemuxConfig(sources=sources, output=output, track_order=order, keep_chapters=False,
                         mux_backend="native", work_dir=tmp_path / "work"))
        reader = MatroskaReader(output)
        subtitle = next(track for track in reader.tracks() if track.track_type == 17)
        blocks = [block for block in reader.blocks() if block.track_number == subtitle.number]
        assert len(blocks) == expected_blocks
        if expected_blocks:
            assert blocks[0].timestamp_ms == 800 + shift


def test_track_tags_of_a_canonicalized_origin_follow_the_rewritten_track(tmp_path: Path) -> None:
    """Ogg (canonicalisé) avec tags copiés : le tag de la piste réécrite suit la sortie."""
    ogg = tmp_path / "tagged.ogg"
    _ffmpeg("-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000:duration=3",
            "-c:a", "libvorbis", "-metadata:s:a:0", "MUSICIAN=KEEP-ME", str(ogg))
    video = _video_source(tmp_path / "video.mkv")
    sources, order = [], []
    for index, path in enumerate((video, ogg)):
        tracks = tracks_from_file_info(FileInspector().inspect(path), file_id=f"o{index}")
        if index == 1:
            tracks = [replace(track, time_shift_ms=600) for track in tracks]
        sources.append(SourceInput(path=path, file_index=index, tracks=tracks, copy_tags=index == 1))
        order.extend((index, track.mkv_tid, track.entry_id) for track in tracks)
    output = tmp_path / "tagged.mkv"
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=True,
                             sync_advanced_audio_rewrite_enabled=True)
    state = wait_task(workflow.run(RemuxConfig(
        sources=sources, output=output, track_order=order, keep_chapters=False,
        mux_backend="native", work_dir=tmp_path / "work",
    )), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    reader = MatroskaReader(output)
    audio = next(track for track in reader.tracks() if track.codec_id == "A_VORBIS")
    assert any(
        tag.targets.get("63c5") == audio.uid and ("MUSICIAN", "KEEP-ME") in tag.values
        for tag in reader.tags()
    )
    # En-tête d'origine : ses tags de piste seulement (aucun ENCODER global en double).
    globals_ = [tag for tag in reader.tags() if not tag.targets]
    assert len(globals_) == len({tag.values for tag in globals_})


def test_preview_of_a_rewritten_variant_is_conditional(tmp_path: Path) -> None:
    config = _config(tmp_path, tmp_path / "out.mkv", backend="native", audio_variant="AC3")
    plan = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=True).compile_plan(config)
    variants = [action for action in plan.preparation_actions if action.kind == "audio_variant"]
    assert len(variants) == 1
    assert variants[0].command == () and "produite par la réécriture" in variants[0].description


@pytest.mark.parametrize("backend", ["native", "ffmpeg"])
def test_delayed_dts_advanced_keeps_its_own_delay(tmp_path: Path, backend: str) -> None:
    """DTS qui démarre 500 ms après la vidéo, avancé de 200 ms : 300 ms en sortie. La copie avec coupe repartirait
    à 0 (retard perdu) : écartée pour une piste qui démarre tard, au profit du décalage simple."""
    source = tmp_path / "late_dts.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=4", "-itsoffset", "0.5", "-f", "lavfi", "-i",
            "sine=frequency=440:sample_rate=48000:duration=3", "-map", "0:v", "-map", "1:a", "-c:v", "ffv1",
            "-c:a", "dca", "-strict", "-2", "-ac", "2", str(source))
    tracks = tracks_from_file_info(FileInspector().inspect(source), file_id="late")
    tracks = [replace(track, time_shift_ms=-200) if track.track_type == "audio" else track for track in tracks]
    output = tmp_path / f"late_{backend}.mkv"
    logs: list[str] = []
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=True,
                             sync_advanced_audio_rewrite_enabled=True)
    workflow.log_message.connect(lambda level, message: logs.append(message))
    state = wait_task(workflow.run(RemuxConfig(
        sources=[SourceInput(path=source, file_index=0, tracks=tracks)], output=output,
        track_order=[(0, track.mkv_tid, track.entry_id) for track in tracks], keep_chapters=False,
        mux_backend=backend, work_dir=tmp_path / "work")), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    expected = "assemblage natif d'un Matroska" if backend == "native" else "démarre après le début de sa source"
    assert any(expected in message for message in logs)
    starts = {stream["codec_type"]: float(stream["start_time"]) for stream in json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,start_time", "-of", "json", str(output)],
        check=True, capture_output=True, text=True).stdout)["streams"]}
    assert abs(starts["audio"] - starts["video"] - 0.3) < 0.002


@pytest.mark.parametrize("backend", ["native", "ffmpeg"])
def test_dts_of_a_source_starting_late_advanced_keeps_its_content(tmp_path: Path, backend: str) -> None:
    """Source entière (vidéo et DTS) à +500 ms, DTS avancé de 200 ms. Les deux backends recalent la source sur son
    départ (vidéo à 0) : les 200 premières millisecondes du DTS passent avant la sortie et sont coupées (FFmpeg :
    copie avec coupe ; natif : blocs sous zéro écartés, la trame suivante gardée à sa place, moins d'une trame)."""
    base = tmp_path / "base.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=4", "-f", "lavfi", "-i",
            "sine=frequency=440:sample_rate=48000:duration=3", "-map", "0:v", "-map", "1:a", "-c:v", "ffv1",
            "-c:a", "dca", "-strict", "-2", "-ac", "2", str(base))
    source = tmp_path / "late_source.mkv"
    _ffmpeg("-itsoffset", "0.5", "-i", str(base), "-map", "0", "-c", "copy", str(source))
    tracks = tracks_from_file_info(FileInspector().inspect(source), file_id="late")
    tracks = [replace(track, time_shift_ms=-200) if track.track_type == "audio" else track for track in tracks]
    output = tmp_path / f"late_{backend}.mkv"
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=True,
                             sync_advanced_audio_rewrite_enabled=True)
    state = wait_task(workflow.run(RemuxConfig(
        sources=[SourceInput(path=source, file_index=0, tracks=tracks)], output=output,
        track_order=[(0, track.mkv_tid, track.entry_id) for track in tracks], keep_chapters=False,
        mux_backend=backend, work_dir=tmp_path / "work")), timeout=180.0)
    assert state["failed"] is None, state["failed"]

    def audio_packets(path: Path) -> int:
        return len(subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "packet=pts",
                                   "-of", "csv=p=0", str(path)], check=True, capture_output=True,
                                  text=True).stdout.split())

    starts = {stream["codec_type"]: float(stream["start_time"]) for stream in json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,start_time", "-of", "json", str(output)],
        check=True, capture_output=True, text=True).stdout)["streams"]}
    frame_s = 512 / 48000
    assert starts["video"] == 0.0
    assert 0 <= starts["audio"] - starts["video"] < frame_s
    assert audio_packets(source) - audio_packets(output) == round(0.2 / frame_s)


def test_rewritten_track_of_a_second_occurrence_keeps_the_shared_file_origin(tmp_path: Path) -> None:
    """Même MKV (départ +500 ms) en deux occurrences : vidéo directe par la première, AC-3 réécrit (retard de 200 ms
    réencodé, silence en tête) par la seconde. Les deux occurrences sont recalées sur le départ du fichier (comme
    FFmpeg) : vidéo à 0 et piste réécrite partie avec elle, comme si une seule occurrence portait les deux pistes."""
    base = tmp_path / "base.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=4", "-f", "lavfi", "-i",
            "sine=frequency=440:sample_rate=48000:duration=3", "-map", "0:v", "-map", "1:a", "-c:v", "ffv1",
            "-c:a", "ac3", "-ac", "2", str(base))
    source = tmp_path / "shared.mkv"
    _ffmpeg("-itsoffset", "0.5", "-i", str(base), "-map", "0", "-c", "copy", str(source))
    tracks = tracks_from_file_info(FileInspector().inspect(source), file_id="shared")
    video = [track for track in tracks if track.track_type == "video"]
    audio = [replace(track, time_shift_ms=200) for track in tracks if track.track_type == "audio"]
    output = tmp_path / "shared_native.mkv"
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=True,
                             sync_advanced_audio_rewrite_enabled=True)
    state = wait_task(workflow.run(RemuxConfig(
        sources=[SourceInput(path=source, file_index=0, tracks=video), SourceInput(path=source, file_index=1, tracks=audio)],
        output=output, track_order=[(0, video[0].mkv_tid, video[0].entry_id), (1, audio[0].mkv_tid, audio[0].entry_id)],
        keep_chapters=False, mux_backend="native", work_dir=tmp_path / "work")), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    starts = {stream["codec_type"]: float(stream["start_time"]) for stream in json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,start_time", "-of", "json", str(output)],
        check=True, capture_output=True, text=True).stdout)["streams"]}
    assert starts["video"] == pytest.approx(0.0, abs=0.002)
    assert abs(starts["audio"] - starts["video"]) < 0.002


@pytest.mark.parametrize("mode", ["variant", "physical"])
def test_native_track_identifiers_are_the_same_on_every_run(tmp_path: Path, mode: str) -> None:
    """Piste produite par un intermédiaire FFmpeg (variante FLAC → AC-3, synchro physique) : mêmes UID de sortie à
    chaque exécution (intermédiaires écrits en bitexact, identité rattachée à la source d'origine)."""
    source = tmp_path / "source.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=2", "-f", "lavfi", "-i",
            "sine=frequency=440:sample_rate=48000:duration=2", "-map", "0:v", "-map", "1:a", "-c:v", "ffv1",
            "-c:a", "flac", str(source))
    tracks = tracks_from_file_info(FileInspector().inspect(source), file_id="uid")
    if mode == "variant":
        tracks = [replace(track, codec="AC3") if track.track_type == "audio" else track for track in tracks]
    else:
        tracks = [replace(track, time_shift_ms=40) if track.track_type == "audio" else track for track in tracks]
    identifiers = []
    for run in range(2):
        output = tmp_path / f"{mode}-{run}.mkv"
        state = wait_task(RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe").run(RemuxConfig(
            sources=[SourceInput(path=source, file_index=0, tracks=tracks)], output=output,
            track_order=[(0, track.mkv_tid, track.entry_id) for track in tracks], keep_chapters=False,
            mux_backend="native", sync_mode="physical" if mode == "physical" else "container",
            work_dir=tmp_path / f"work-{run}")), timeout=180.0)
        assert state["failed"] is None, state["failed"]
        identifiers.append([track.uid for track in MatroskaReader(output).tracks()])
    assert identifiers[0] == identifiers[1]


def _sup(sets: list[tuple[int, list[bytes]]]) -> bytes:
    """Flux PGS brut (.sup) : jeux (instant en ms, segments)."""
    out = bytearray()
    for time_ms, segments in sets:
        pts = time_ms * 90
        for item in segments:
            out += b"PG" + pts.to_bytes(4, "big") + pts.to_bytes(4, "big") + item
    return bytes(out)


def _shown(path: Path, times_ms: tuple[int, ...]) -> list[bool]:
    """Oracle PGS par décodage (``core.bluray_p7.pgs.Chronology`` : jeux décodés, durées Matroska comprises) : image
    affichée à chaque instant."""
    from core.bluray_p7.pgs import Chronology, split_segments

    reader = MatroskaReader(path)
    number = next(track.number for track in reader.tracks() if track.track_type == 17)
    built = Chronology()
    for block in reader.blocks(track_numbers={number}):
        built.add(block.timestamp_ms, split_segments(block.payload), block.duration_ms)
    changes = built.finish()
    shown = []
    for time in times_ms:
        current = [change for change in changes if change.time <= time]
        shown.append(bool(current) and not current[-1].empty)
    return shown


def _pgs_remux(tmp_path: Path, sets: list[tuple[int, list[bytes]]], shift_ms: int,
               sync_mode: str = "container", video_s: float = 0.0) -> tuple[Path, Path]:
    sup = tmp_path / "in.sup"
    sup.write_bytes(_sup(sets))
    source = tmp_path / "pgs.mkv"
    _ffmpeg("-copyts", "-itsoffset", str(video_s), "-f", "lavfi", "-i", "color=s=64x64:r=25:d=2", "-i", str(sup),
            "-map", "0:v", "-map", "1:s", "-c:v", "ffv1", "-c:s", "copy", str(source))
    tracks = tracks_from_file_info(FileInspector().inspect(source), file_id="pgs")
    tracks = [replace(track, time_shift_ms=shift_ms) if track.track_type == "subtitle" else track for track in tracks]
    output = tmp_path / "pgs_native.mkv"
    state = wait_task(RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe").run(RemuxConfig(
        sources=[SourceInput(path=source, file_index=0, tracks=tracks)], output=output,
        track_order=[(0, track.mkv_tid, track.entry_id) for track in tracks], keep_chapters=False,
        mux_backend="native", sync_mode=sync_mode, work_dir=tmp_path / "work")), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    return source, output


@pytest.mark.parametrize("detached", [False, True])
@pytest.mark.parametrize("prepared", [False, True])
def test_native_negative_delay_keeps_a_pgs_display_that_overlaps_zero(tmp_path: Path, monkeypatch, prepared: bool,
                                                                      detached: bool) -> None:
    """PGS affiché de 600 à 1 200 ms (jeu de préparation sans changement à 700 ms), décalé de −800 ms : visible de 0
    à 400 ms (état à zéro repris depuis le début d'époque), plus rien ensuite (D2) ; aussi quand la route du
    sous-titre quitte la lecture partagée (file au-delà du budget)."""
    from core.matroska import assembly
    from tests._bluray_ts import end, erase, pcs, subtitle, wds

    if detached:
        monkeypatch.setattr(assembly, "SHARED_READ_QUEUE_BYTES", 0)
    sets = [(600, subtitle(1))]
    if prepared:
        sets.append((700, [pcs([(0, 0, False, 100, 900)], state=0), wds([(0, 100, 900, 4, 2)]), end()]))
    sets.append((1200, erase()))
    source, output = _pgs_remux(tmp_path, sets, -800)
    assert _shown(source, (200, 600, 800, 1199, 1200)) == [False, True, True, True, False]  # source telle que lue
    assert _shown(output, (0, 200, 399, 400, 800)) == [True, True, True, False, False]


def test_native_negative_delay_keeps_pgs_resources_reused_after_a_blank_screen(tmp_path: Path) -> None:
    """Composition à 500 ms, effacement à 700 ms, objet réaffiché à 1 000 ms sans être renvoyé, décalés de −800 ms :
    écran vide à 0, objet affiché de 200 à 500 ms (ressources de l'époque reprises à zéro)."""
    from tests._bluray_ts import end, erase, pcs, subtitle, wds

    sets = [(500, subtitle(1)), (700, erase()),
            (1000, [pcs([(0, 0, False, 100, 900)], state=0), wds([(0, 100, 900, 4, 2)]), end()]), (1300, erase())]
    source, output = _pgs_remux(tmp_path, sets, -800)
    assert _shown(source, (500, 700, 1000, 1300)) == [True, False, True, False]
    assert _shown(output, (0, 199, 200, 499, 500)) == [False, False, True, True, False]


def test_native_negative_delay_shortens_a_text_cue_that_overlaps_zero(tmp_path: Path) -> None:
    """Réplique SRT de 600 à 1 200 ms décalée de −800 ms : gardée de 0 à 400 ms."""
    srt = tmp_path / "in.srt"
    srt.write_text("1\n00:00:00,600 --> 00:00:01,200\nBonjour\n\n2\n00:00:01,500 --> 00:00:01,800\nSuite\n",
                   encoding="utf-8")
    source = tmp_path / "srt.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=2", "-i", str(srt), "-map", "0:v", "-map", "1:s", "-c:v", "ffv1",
            "-c:s", "srt", str(source))
    tracks = tracks_from_file_info(FileInspector().inspect(source), file_id="srt")
    tracks = [replace(track, time_shift_ms=-800) if track.track_type == "subtitle" else track for track in tracks]
    output = tmp_path / "srt_native.mkv"
    state = wait_task(RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe").run(RemuxConfig(
        sources=[SourceInput(path=source, file_index=0, tracks=tracks)], output=output,
        track_order=[(0, track.mkv_tid, track.entry_id) for track in tracks], keep_chapters=False,
        mux_backend="native", work_dir=tmp_path / "work")), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    cues = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "s", "-show_entries", "packet=pts_time,duration_time", "-of", "json",
         str(output)], check=True, capture_output=True, text=True).stdout)["packets"]
    assert [(float(cue["pts_time"]), float(cue["duration_time"])) for cue in cues] == [(0.0, 0.4), (0.7, 0.3)]


def test_physical_sync_keeps_a_constant_pgs_delay_as_an_assembly_offset(tmp_path: Path) -> None:
    """Synchro physique, PGS décalé de −800 ms (constant) : aucune transformation nécessaire, l'assemblage natif le
    place (visible de 0 à 400 ms) au lieu d'un refus « bitmap non pris en charge »."""
    from tests._bluray_ts import erase, subtitle

    _source, output = _pgs_remux(tmp_path, [(600, subtitle(1)), (1200, erase())], -800, sync_mode="physical")
    assert _shown(output, (0, 399, 400)) == [True, True, False]


def test_physical_sync_keeps_a_pgs_delay_on_a_matroska_starting_late(tmp_path: Path) -> None:
    """PGS de 1 100 à 1 700 ms dans un MKV dont la vidéo démarre vers 500 ms : recalé sur ce départ, puis décalé de
    −800 ms (visible de 0 jusqu'à l'effacement recalé), vidéo à 0."""
    from tests._bluray_ts import erase, subtitle

    source, output = _pgs_remux(tmp_path, [(1100, subtitle(1)), (1700, erase())], -800, sync_mode="physical",
                                video_s=0.5)

    def first_video_ms(path: Path) -> int:
        reader = MatroskaReader(path)
        video = next(track.number for track in reader.tracks() if track.track_type == 1)
        return next(reader.blocks(track_numbers={video}, read_payload=False)).timestamp_ms

    origin = first_video_ms(source)  # départ réel de la vidéo (≈ 500 ms)
    assert first_video_ms(output) == 0
    end = 1700 - origin - 800
    assert _shown(output, (0, end - 1, end)) == [True, True, False]


def test_physical_sync_with_ffmpeg_keeps_a_shifted_pgs_display_that_overlaps_zero(tmp_path: Path) -> None:
    """Muxage FFmpeg : l'image PGS qui chevauche zéro, perdue par un décalage conteneur (D2), est recalée en natif
    (lot B8) et garde sa partie visible."""
    from tests._bluray_ts import erase, subtitle

    sup = tmp_path / "in.sup"
    sup.write_bytes(_sup([(600, subtitle(1)), (1200, erase())]))
    source = tmp_path / "pgs.mkv"
    _ffmpeg("-copyts", "-f", "lavfi", "-i", "color=s=64x64:r=25:d=2", "-i", str(sup), "-map", "0:v", "-map", "1:s",
            "-c:v", "ffv1", "-c:s", "copy", str(source))
    tracks = tracks_from_file_info(FileInspector().inspect(source), file_id="pgs")
    tracks = [replace(track, time_shift_ms=-800) if track.track_type == "subtitle" else track for track in tracks]
    output = tmp_path / "out.mkv"
    state = wait_task(RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe").run(RemuxConfig(
        sources=[SourceInput(path=source, file_index=0, tracks=tracks)], output=output,
        track_order=[(0, track.mkv_tid, track.entry_id) for track in tracks], keep_chapters=False,
        mux_backend="ffmpeg", sync_mode="physical", work_dir=tmp_path / "work")), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    assert _shown(output, (100, 300, 500)) == [True, True, False]


@pytest.mark.parametrize("sync_mode", ["container", "physical"])
def test_global_timeline_shift_is_applied_before_a_rewrite_clips_at_zero(tmp_path: Path, sync_mode: str) -> None:
    """Source décalée en bloc de 12 ms (artefact P7 en avance), réplique de 990 à 1 995 ms avancée de 1 000 ms : la
    translation entre dans la réécriture avant l'écrêtage à zéro — réplique de 2 à 1 007 ms, rien de perdu."""
    srt = tmp_path / "in.srt"
    srt.write_text("1\n00:00:00,990 --> 00:00:01,995\nBonjour\n", encoding="utf-8")
    source = tmp_path / "srt.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=3", "-i", str(srt), "-map", "0:v", "-map", "1:s", "-c:v", "ffv1",
            "-c:s", "srt", str(source))
    tracks = tracks_from_file_info(FileInspector().inspect(source), file_id="srt")
    tracks = [replace(track, time_shift_ms=-1000) if track.track_type == "subtitle" else track for track in tracks]
    output = tmp_path / f"shifted_{sync_mode}.mkv"
    state = wait_task(RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe").run(RemuxConfig(
        sources=[SourceInput(path=source, file_index=0, tracks=tracks, timeline_shift_ms=12)], output=output,
        track_order=[(0, track.mkv_tid, track.entry_id) for track in tracks], keep_chapters=False,
        mux_backend="native", sync_mode=sync_mode, work_dir=tmp_path / "work")), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    cues = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "s", "-show_entries", "packet=pts_time,duration_time", "-of", "json",
         str(output)], check=True, capture_output=True, text=True).stdout)["packets"]
    assert [(round(float(cue["pts_time"]), 3), round(float(cue["duration_time"]), 3)) for cue in cues] == [(0.002, 1.005)]


def test_copied_chapters_follow_the_global_timeline_shift_of_their_source(tmp_path: Path) -> None:
    """Chapitres copiés d'une source décalée en bloc de 12 ms : début et fin translatés comme ses pistes."""
    meta = tmp_path / "meta.txt"
    meta.write_text(";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=1000\nEND=2000\ntitle=Un\n", encoding="utf-8")
    source = tmp_path / "chap.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=3", "-i", str(meta), "-map", "0:v", "-map_chapters", "1",
            "-c:v", "ffv1", str(source))
    tracks = tracks_from_file_info(FileInspector().inspect(source), file_id="chap")
    output = tmp_path / "chap_native.mkv"
    state = wait_task(RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe").run(RemuxConfig(
        sources=[SourceInput(path=source, file_index=0, tracks=tracks, has_chapters=True, timeline_shift_ms=12)],
        output=output, track_order=[(0, track.mkv_tid, track.entry_id) for track in tracks], keep_chapters=True,
        mux_backend="native", work_dir=tmp_path / "work")), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    chapters = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_chapters", "-of", "json", str(output)],
                                         check=True, capture_output=True, text=True).stdout)["chapters"]
    assert [(float(chapter["start_time"]), float(chapter["end_time"])) for chapter in chapters] == [(1.012, 2.012)]
