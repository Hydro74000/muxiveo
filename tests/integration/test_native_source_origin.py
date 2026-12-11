"""Matroska qui démarre après zéro : l'assemblage natif recale chaque source sur son départ, comme FFmpeg recale
chaque entrée et comme l'analyse de synchro lit les pistes (remux et encodage, avec et sans synchro)."""
from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from core.inspector import FileInspector
from core.workflows.encode.models import AudioTrackSettings, EncodeConfig, VideoEncodeSettings
from core.workflows.encode.workflow import EncodeWorkflow
from core.workflows.remux import RemuxWorkflow
from core.workflows.remux_models import RemuxConfig, SourceInput, tracks_from_file_info

from ._synth import wait_task

pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                       reason="ffmpeg/ffprobe requis"),
    pytest.mark.usefixtures("qt_app"),
]

_CHAPTERS = """;FFMETADATA1
[CHAPTER]
TIMEBASE=1/1000
START=1000
END=2000
title=Un
[CHAPTER]
TIMEBASE=1/1000
START=2000
END=6000
title=Deux
"""


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def _source(path: Path, video_s: float, audio_s: float, *, chapters: bool = False,
            subtitle_s: float | None = None, subtitle_gap_s: float | None = None) -> Path:
    """Vidéo à ``video_s``, AC-3 à ``audio_s`` portant un bip de 100 ms à 0,5 s de son début, réplique SRT de 0,5 s à
    ``subtitle_s`` (horodatages gardés), suivie d'une seconde ``subtitle_gap_s`` plus tard."""
    base = path.with_name(f"{path.stem}.base.mkv")
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=6",
            "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000:duration=0.1",
            "-filter_complex", "[1:a]adelay=500:all=1,apad=whole_dur=5[a]",
            "-map", "0:v", "-map", "[a]", "-c:v", "ffv1", "-c:a", "ac3", str(base))
    args = ["-itsoffset", str(video_s), "-i", str(base), "-itsoffset", str(audio_s), "-i", str(base)]
    maps = ["-map", "0:v", "-map", "1:a"]
    if subtitle_s is not None:
        srt = path.with_suffix(".srt")
        text = "1\n00:00:00,000 --> 00:00:00,500\nRéplique\n"
        if subtitle_gap_s is not None:
            gap_ms = round(subtitle_gap_s * 1000)
            text += f"\n2\n00:00:{gap_ms // 1000:02d},{gap_ms % 1000:03d} --> 00:00:{gap_ms // 1000:02d},{gap_ms % 1000 + 400:03d}\nSuite\n"
        srt.write_text(text, encoding="utf-8")
        args += ["-itsoffset", str(subtitle_s), "-i", str(srt)]
        maps += ["-map", "2:s"]
    if chapters:
        meta = path.with_suffix(".txt")
        meta.write_text(_CHAPTERS, encoding="utf-8")
        args += ["-i", str(meta), "-map_chapters", str(3 if subtitle_s is not None else 2)]
    _ffmpeg(*args, *maps, "-c", "copy", "-copyts", str(path))
    return path


def _first_packets(path: Path) -> list[float]:
    """Premier horodatage de chaque piste (ordre des pistes)."""
    payload = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "packet=stream_index,pts_time", "-of", "json", str(path)],
        check=True, capture_output=True, text=True).stdout)
    first: dict[int, float] = {}
    for packet in payload["packets"]:
        first.setdefault(int(packet["stream_index"]), float(packet["pts_time"]))
    return [first[index] for index in sorted(first)]


def _subtitle_times(path: Path) -> list[float]:
    """Instants des paquets de la première piste de sous-titres."""
    payload = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "s:0", "-show_entries", "packet=pts_time", "-of", "json",
         str(path)], check=True, capture_output=True, text=True).stdout)
    return [float(packet["pts_time"]) for packet in payload["packets"]]


def _starts(path: Path) -> tuple[float, list[float]]:
    """Départ de la vidéo et débuts des chapitres (s)."""
    payload = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=start_time",
         "-show_chapters", "-of", "json", str(path)], check=True, capture_output=True, text=True).stdout)
    return (float(payload["streams"][0]["start_time"]),
            [float(chapter["start_time"]) for chapter in payload.get("chapters", [])])


def _beep_from_video(path: Path) -> float:
    """Instant du bip (fin du premier silence) moins le départ de la vidéo, dans la chronologie du fichier."""
    log = subprocess.run(["ffmpeg", "-hide_banner", "-copyts", "-i", str(path), "-map", "0:a:0",
                          "-af", "silencedetect=n=-30dB:d=0.05", "-f", "null", "-"],
                         capture_output=True, text=True).stderr
    ends = [float(line.split("silence_end: ")[1].split()[0]) for line in log.splitlines() if "silence_end" in line]
    assert ends, log[-2000:]
    return ends[0] - _starts(path)[0]


def _remux(tmp_path: Path, output: Path, sources: list[Path], *, backend: str, audio_shift_ms: int = 0,
           rewrite: bool = False, mode: str = "container", chapters: bool = False,
           drop: frozenset[str] = frozenset()) -> Path:
    """Vidéo de la première source, audio de la dernière (décalé de ``audio_shift_ms``)."""
    inputs: list[SourceInput] = []
    order: list[tuple[int, int, str]] = []
    for index, path in enumerate(sources):
        tracks = tracks_from_file_info(FileInspector().inspect(path), file_id=f"src-{index}")
        if len(sources) > 1:
            kept = "video" if index == 0 else "audio"
            tracks = [track for track in tracks if track.track_type == kept]
        tracks = [track for track in tracks if track.track_type not in drop]
        tracks = [replace(track, time_shift_ms=audio_shift_ms) if track.track_type == "audio" else track
                  for track in tracks]
        inputs.append(SourceInput(path=path, file_index=index, tracks=tracks, has_chapters=chapters and index == 0))
        order.extend((index, track.mkv_tid, track.entry_id) for track in tracks)
    config = RemuxConfig(sources=inputs, output=output, track_order=order, keep_chapters=chapters,
                         mux_backend=backend, work_dir=tmp_path / "work", sync_mode=mode)
    workflow = RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe", sync_rewrite_enabled=rewrite)
    state = wait_task(workflow.run(config), timeout=180.0)
    assert state["failed"] is None, state["failed"]
    return output


@pytest.mark.parametrize(("audio_shift_ms", "rewrite", "mode"), [
    (0, False, "container"), (-300, False, "container"), (-300, True, "container"), (-300, False, "physical"),
    (400, True, "container"),
])
def test_foreign_matroska_starting_late_is_placed_like_ffmpeg(
        tmp_path: Path, audio_shift_ms: int, rewrite: bool, mode: str) -> None:
    """Audio d'un Matroska dont toutes les pistes démarrent à 2 s, vidéo d'une source à 0 : bip à 0,5 s de la vidéo
    (+ décalage) avec les deux backends ; sans recalage, le natif le plaçait 2 s plus tard."""
    video = _source(tmp_path / "video.mkv", 0.0, 0.0)
    foreign = _source(tmp_path / "foreign.mkv", 2.0, 2.0)
    expected = 0.5 + audio_shift_ms / 1000
    for backend in ("ffmpeg", "native"):
        output = _remux(tmp_path, tmp_path / f"{backend}.mkv", [video, foreign], backend=backend,
                        audio_shift_ms=audio_shift_ms, rewrite=rewrite, mode=mode)
        assert _beep_from_video(output) == pytest.approx(expected, abs=0.005), backend


@pytest.mark.parametrize(("audio_shift_ms", "rewrite"), [(0, False), (-300, False), (-300, True)])
def test_single_matroska_starting_late_is_placed_like_ffmpeg(
        tmp_path: Path, audio_shift_ms: int, rewrite: bool) -> None:
    """Vidéo à 1 s, audio à 0,7 s (départ du fichier) : sortie recalée sur ce départ par les deux backends, bip à
    0,2 s de la vidéo (+ décalage)."""
    source = _source(tmp_path / "late.mkv", 1.0, 0.7)
    for backend in ("ffmpeg", "native"):
        output = _remux(tmp_path, tmp_path / f"{backend}.mkv", [source], backend=backend,
                        audio_shift_ms=audio_shift_ms, rewrite=rewrite)
        assert _starts(output)[0] == pytest.approx(0.3, abs=0.002), backend
        assert _beep_from_video(output) == pytest.approx(0.2 + audio_shift_ms / 1000, abs=0.005), backend


def test_chapters_of_a_matroska_starting_late_follow_its_tracks(tmp_path: Path) -> None:
    """Chapitres à 1 s et 2 s d'un fichier qui démarre à 0,7 s : 0,3 s et 1,3 s dans les deux sorties."""
    source = _source(tmp_path / "late.mkv", 1.0, 0.7, chapters=True)
    for backend in ("ffmpeg", "native"):
        output = _remux(tmp_path, tmp_path / f"{backend}.mkv", [source], backend=backend, chapters=True)
        assert _starts(output)[1] == pytest.approx([0.3, 1.3], abs=0.002), backend


def _encode(tmp_path: Path, output: Path, *, video_source: Path, audio_source: Path, video_codec: str,
            audio_codec: str, backend: str, extra_video: Path | None = None, subtitles: bool = False,
            chapters: bool = False) -> Path:
    videos = [VideoEncodeSettings(codec=video_codec, crf=30, preset="ultrafast", source_path=video_source,
                                  stream_index=0)]
    if extra_video is not None:
        videos.append(VideoEncodeSettings(codec=video_codec, crf=30, preset="ultrafast", source_path=extra_video,
                                          stream_index=0))
    config = EncodeConfig(
        video_source, output, work_dir=tmp_path / f"work-{output.stem}", video=videos[0],
        video_tracks=videos if extra_video is not None else [],
        audio_tracks=[AudioTrackSettings(1, codec=audio_codec, source_path=audio_source)],
        subtitle_tracks=[(video_source, 2)] if subtitles else [], copy_subtitles=False, keep_chapters=chapters,
        mux_backend=backend,
    )
    state = wait_task(EncodeWorkflow(ffmpeg_bin="ffmpeg", generate_nfo=False).run(config), timeout=300.0)
    assert state["failed"] is None, state["failed"]
    return output


@pytest.mark.parametrize(("video_codec", "audio_codec", "foreign", "multi"), [
    ("libx264", "copy", False, False),   # vidéo réencodée, audio copié de la même source
    ("libx264", "copy", True, False),    # audio copié d'un Matroska étranger qui démarre à 2,5 s
    ("copy", "aac", False, False),       # vidéo copiée, audio réencodé
    ("libx264", "copy", False, True),    # deux vidéos (assemblage multi-pistes)
])
def test_encode_tracks_of_a_matroska_starting_late_are_placed_like_ffmpeg(
        tmp_path: Path, video_codec: str, audio_codec: str, foreign: bool, multi: bool) -> None:
    """Source à 0,7 s (vidéo à 1 s) : bip à 0,2 s de la vidéo quel que soit le chemin, comme FFmpeg ; sans recalage,
    la vidéo réencodée partait recalée et l'audio copié gardait son horodatage brut (0,7 s d'écart)."""
    source = _source(tmp_path / "late.mkv", 1.0, 0.7)
    other = _source(tmp_path / "other.mkv", 3.0, 2.5)
    audio_source = other if foreign else source
    # Bip à 0,5 s du début de son audio ; chaque source recalée sur son départ (0,7 s ou 2,5 s) : 0,2 s de la vidéo.
    expected = 0.2
    for backend in ("ffmpeg", "native"):
        output = _encode(tmp_path, tmp_path / f"{backend}.mkv", video_source=source, audio_source=audio_source,
                         video_codec=video_codec, audio_codec=audio_codec, backend=backend,
                         extra_video=other if multi else None)
        # Tolérance : FFmpeg retarde parfois la vidéo d'une trame AC-3 (32 ms) au muxage direct.
        assert _beep_from_video(output) == pytest.approx(expected, abs=0.035), backend
        if multi:
            # Seconde vidéo (départ 3 s d'une source à 2,5 s) : 0,5 s ; première : 0,3 s.
            first = _first_packets(output)
            assert first[1] - first[0] == pytest.approx(0.2, abs=0.002), backend


@pytest.mark.parametrize("subtitle_s", [0.0, 0.1])
@pytest.mark.parametrize("keep_subtitle", [False, True])
def test_an_early_subtitle_moves_the_remux_output_like_ffmpeg(
        tmp_path: Path, subtitle_s: float, keep_subtitle: bool) -> None:
    """Image et son à 2 s, réplique à ``subtitle_s`` (plus d'une seconde d'avance : hors départ de FFmpeg). Réplique
    écartée : vidéo à 0 ; retenue : gardée à son instant, toute la sortie avance d'autant (FFmpeg), aussi en natif."""
    source = _source(tmp_path / "early.mkv", 2.0, 2.0, subtitle_s=subtitle_s)
    lead = 2.0 - subtitle_s if keep_subtitle else 0.0
    for backend in ("ffmpeg", "native"):
        output = _remux(tmp_path, tmp_path / f"{backend}.mkv", [source], backend=backend,
                        drop=frozenset() if keep_subtitle else frozenset({"subtitle"}))
        first = _first_packets(output)
        assert first[0] == pytest.approx(lead, abs=0.002), backend
        if keep_subtitle:
            assert first[2] == pytest.approx(0.0, abs=0.002), backend
        assert _beep_from_video(output) == pytest.approx(0.5, abs=0.005), backend


@pytest.mark.parametrize(("video_s", "audio_s", "subtitle_s", "expected"), [
    (1.0, 0.7, 1.5, (0.3, 0.8)),   # départ 0,7 s : vidéo 0,3 s, réplique 0,8 s
    (2.0, 2.0, 0.1, (1.9, 0.0)),   # réplique 1,9 s avant le départ : gardée à 0, vidéo à 1,9 s
])
def test_encode_subtitles_and_chapters_of_a_matroska_starting_late_follow_ffmpeg(
        tmp_path: Path, video_s: float, audio_s: float, subtitle_s: float, expected: tuple[float, float]) -> None:
    """Vidéo réencodée, audio et sous-titre copiés, chapitres (1 s, 2 s) : mêmes instants que le muxage FFmpeg ;
    chapitres avancés avec les pistes quand une réplique antérieure au départ décale toute la sortie (natif)."""
    source = _source(tmp_path / "late.mkv", video_s, audio_s, chapters=True, subtitle_s=subtitle_s)
    origin = expected[0] - video_s
    for backend in ("ffmpeg", "native"):
        output = _encode(tmp_path, tmp_path / f"{backend}.mkv", video_source=source, audio_source=source,
                         video_codec="libx264", audio_codec="copy", backend=backend, subtitles=True, chapters=True)
        first = _first_packets(output)
        assert (first[0], first[2]) == pytest.approx(expected, abs=0.035), backend
        assert _beep_from_video(output) == pytest.approx(audio_s + 0.5 - video_s, abs=0.035), backend
        if backend == "native" or expected[1] > 0:
            # Chapitres sur la chronologie des pistes ; FFmpeg ne décale que les paquets pour garder une réplique
            # antérieure au départ (avoid_negative_ts), pas les chapitres : le natif les garde avec les pistes.
            assert _starts(output)[1] == pytest.approx([1.0 + origin, 2.0 + origin], abs=0.002), backend


def test_encode_aliased_lines_of_a_matroska_starting_late_keep_their_own_delay(tmp_path: Path) -> None:
    """Deux lignes du même audio (100 ms, 450 ms) d'une source à 0,7 s : recalées sur ce départ comme la vidéo."""
    from core.workflows.common.track_types import TrackOffset

    source = _source(tmp_path / "late.mkv", 1.0, 0.7)
    for backend in ("ffmpeg", "native"):
        output = tmp_path / f"{backend}.mkv"
        config = EncodeConfig(
            source, output, work_dir=tmp_path / f"work-{backend}",
            video=VideoEncodeSettings(codec="copy", stream_index=0),
            audio_tracks=[AudioTrackSettings(1, source_path=source, track_entry_id="a1"),
                          AudioTrackSettings(1, source_path=source, track_entry_id="a2")],
            copy_subtitles=False, keep_chapters=False, mux_backend=backend,
            track_time_offsets=[TrackOffset("audio", source, 1, 100, track_entry_id="a1"),
                                TrackOffset("audio", source, 1, 450, track_entry_id="a2")],
        )
        state = wait_task(EncodeWorkflow(ffmpeg_bin="ffmpeg", generate_nfo=False).run(config), timeout=300.0)
        assert state["failed"] is None, state["failed"]
        assert _first_packets(output) == pytest.approx([0.3, 0.1, 0.45], abs=0.006), backend


@pytest.mark.parametrize(("delay_ms", "expected"), [
    (2500, (0.0, 0.6)),   # réplique placée après le départ : aucune avance (comme FFmpeg)
    (-300, (2.2, 0.0)),   # réplique 2,2 s avant l'image : gardée à 0, toute la sortie avance de 2,2 s
])
def test_an_early_subtitle_lead_includes_the_track_delay(
        tmp_path: Path, delay_ms: int, expected: tuple[float, float]) -> None:
    """Image et son à 2 s, réplique à 0,1 s décalée de ``delay_ms`` : l'avance tient compte du délai de la piste.
    Le muxage FFmpeg de Muxiveo place l'image à 0 dans les deux cas (réplique à −300 ms : ramenée à 0, hors de sa
    place) : comparé seulement quand la réplique arrive après le départ."""
    source = _source(tmp_path / "early.mkv", 2.0, 2.0, subtitle_s=0.1)
    for backend in ("ffmpeg", "native") if delay_ms > 0 else ("native",):
        inputs = tracks_from_file_info(FileInspector().inspect(source), file_id="early")
        tracks = [replace(track, time_shift_ms=delay_ms) if track.track_type == "subtitle" else track
                  for track in inputs]
        output = tmp_path / f"{backend}.mkv"
        state = wait_task(RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe").run(RemuxConfig(
            sources=[SourceInput(path=source, file_index=0, tracks=tracks)], output=output,
            track_order=[(0, track.mkv_tid, track.entry_id) for track in tracks], keep_chapters=False,
            mux_backend=backend, work_dir=tmp_path / "work")), timeout=180.0)
        assert state["failed"] is None, state["failed"]
        first = _first_packets(output)
        assert (first[0], first[2]) == pytest.approx(expected, abs=0.002), backend


@pytest.mark.parametrize(("mode", "rewrite", "mirror"), [
    ("container", True, False),   # réécriture texte du conteneur
    ("physical", False, False),   # synchro physique, délai propre
    ("physical", False, True),    # synchro physique, délai miroir hérité de l'audio
])
@pytest.mark.parametrize(("delay_ms", "expected"), [
    (2500, [0.6, 3.5]),   # répliques à leur place (brut − départ + délai), image à 0
    (-300, [0.7]),        # réplique antérieure passée sous zéro : coupée (comme FFmpeg), la suivante à sa place
])
def test_a_rewritten_early_subtitle_keeps_its_raw_timing(
        tmp_path: Path, mode: str, rewrite: bool, mirror: bool, delay_ms: int, expected: list[float]) -> None:
    """Image et son à 2 s, répliques à 0,1 s et 3 s. Une piste réécrite ou préparée est extraite avec ses horodatages
    bruts : FFmpeg ramenait la réplique antérieure au départ à zéro en décalant toute la piste (+1,9 s), et
    l'assemblage natif avançait la sortie pour une réplique que le délai (miroir compris) plaçait déjà après zéro."""
    source = _source(tmp_path / "early.mkv", 2.0, 2.0, subtitle_s=0.1, subtitle_gap_s=2.9)
    for backend in ("ffmpeg", "native"):
        inputs = tracks_from_file_info(FileInspector().inspect(source), file_id="early")
        delayed = "audio" if mirror else "subtitle"
        tracks = [replace(track, time_shift_ms=delay_ms) if track.track_type == delayed else track
                  for track in inputs]
        output = tmp_path / f"{backend}.mkv"
        state = wait_task(RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe",
                                        sync_rewrite_enabled=rewrite).run(RemuxConfig(
            sources=[SourceInput(path=source, file_index=0, tracks=tracks)], output=output,
            track_order=[(0, track.mkv_tid, track.entry_id) for track in tracks], keep_chapters=False,
            mux_backend=backend, work_dir=tmp_path / f"work-{backend}", sync_mode=mode)), timeout=180.0)
        assert state["failed"] is None, state["failed"]
        assert _first_packets(output)[0] == pytest.approx(0.0, abs=0.002), backend
        assert _subtitle_times(output) == pytest.approx(expected, abs=0.002), backend


@pytest.mark.parametrize(("delay_ms", "expected"), [(2500, [0.6, 3.5]), (-300, [0.7])])
def test_encode_rewritten_early_subtitle_keeps_its_raw_timing(
        tmp_path: Path, delay_ms: int, expected: list[float]) -> None:
    """Sous-titre réécrit à l'encodage (image et son à 2 s, répliques à 0,1 s et 3 s) : extrait avec ses horodatages
    bruts, comme la lecture directe ; la réplique passée sous zéro est coupée. Calibration à coupure (au-delà des
    répliques) : réécriture imposée aux deux backends."""
    from core.workflows.common.track_types import TrackOffset
    from core.workflows.sync_calibration import SyncCalibration, SyncSegment

    calibration = SyncCalibration((SyncSegment(0, delay_ms), SyncSegment(60_000, delay_ms + 500))).to_dict()
    source = _source(tmp_path / "early.mkv", 2.0, 2.0, subtitle_s=0.1, subtitle_gap_s=2.9)
    for backend in ("ffmpeg", "native"):
        output = tmp_path / f"{backend}.mkv"
        config = EncodeConfig(
            source, output, work_dir=tmp_path / f"work-{backend}",
            video=VideoEncodeSettings(codec="copy", stream_index=0),
            audio_tracks=[AudioTrackSettings(1, source_path=source)], subtitle_tracks=[(source, 2)],
            copy_subtitles=False, keep_chapters=False, mux_backend=backend,
            track_time_offsets=[TrackOffset("subtitle", source, 2, delay_ms, calibration=calibration)],
        )
        state = wait_task(EncodeWorkflow(ffmpeg_bin="ffmpeg", generate_nfo=False, sync_rewrite_enabled=True)
                          .run(config), timeout=300.0)
        assert state["failed"] is None, state["failed"]
        assert _first_packets(output)[0] == pytest.approx(0.0, abs=0.002), backend
        assert _subtitle_times(output) == pytest.approx(expected, abs=0.002), backend


_ASS_HEAD = """[Script Info]
ScriptType: v4.00+

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, \
StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,1,0,2,10,10,10,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def _cue_text(kind: str, cues: tuple[float, ...]) -> str:
    """Répliques de 0,5 s aux instants absolus ``cues`` (s)."""
    def stamp(seconds: float, ass: bool) -> str:
        ms = round(seconds * 1000)
        hours, rest = divmod(ms, 3_600_000)
        minutes, rest = divmod(rest, 60_000)
        return (f"{hours}:{minutes:02d}:{rest // 1000:02d}.{rest % 1000 // 10:02d}" if ass
                else f"{hours:02d}:{minutes:02d}:{rest // 1000:02d},{rest % 1000:03d}")
    if kind == "ass":
        return _ASS_HEAD + "".join(f"Dialogue: 0,{stamp(cue, True)},{stamp(cue + 0.5, True)},Default,,0,0,0,,R{index}\n"
                                   for index, cue in enumerate(cues))
    return "\n".join(f"{index + 1}\n{stamp(cue, False)} --> {stamp(cue + 0.5, False)}\nR{index}\n"
                     for index, cue in enumerate(cues))


@pytest.mark.parametrize(("video_s", "cues", "kind", "calibration", "expected"), [
    # Départ à −200 ms, réplique brute à 0,1 s (0,3 s recalée), coupure à 100 ms (+150 ms au-delà) : 0,45 s.
    (-0.2, (0.1,), "srt", ((0, 0.0), (100, 150.0)), [0.45]),
    # Départ à 10 h, réplique ASS 0,1 s plus tard, +250 ms : 0,35 s (l'ASS plafonne ses instants à 9:59:59.99).
    (36000.0, (36000.1,), "ass", ((0, 250.0),), [0.35]),
    # Même cas, piste ASS qui couvre plus de dix heures (réplique à 0, coupée par le recalage).
    (36000.0, (0.0, 36000.1), "ass", ((0, 250.0),), [0.35]),
    # Réplique ASS 1,9 s avant l'image, +2,5 s : 0,6 s (instant négatif écrit signé par FFmpeg, lu par le recalage).
    (2.0, (0.1, 3.0), "ass", ((0, 2500.0),), [0.6, 3.5]),
])
@pytest.mark.parametrize(("mode", "rewrite"), [("container", True), ("physical", False)])
def test_a_rewritten_subtitle_is_extracted_from_a_safe_base(
        tmp_path: Path, video_s: float, cues: tuple[float, ...], kind: str, calibration: tuple,
        expected: list[float], mode: str, rewrite: bool) -> None:
    """Extraction en -copyts décalée d'une base sûre : départ négatif (calibration à coupure restée valide), départ
    lointain (ASS non plafonné), réplique ASS en avance."""
    from core.workflows.sync_calibration import SyncCalibration, SyncSegment

    base = tmp_path / "base.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=25:d=4", "-c:v", "ffv1", str(base))
    text = tmp_path / f"cue.{kind}"
    text.write_text(_cue_text(kind, cues), encoding="utf-8")
    source = tmp_path / "source.mkv"
    _ffmpeg("-itsoffset", str(video_s), "-i", str(base), "-i", str(text), "-map", "0:v", "-map", "1:s", "-c", "copy",
            "-copyts", "-avoid_negative_ts", "disabled", str(source))
    payload = SyncCalibration(tuple(SyncSegment(start, shift) for start, shift in calibration)).to_dict()
    for backend in ("ffmpeg", "native"):
        inputs = tracks_from_file_info(FileInspector().inspect(source), file_id="safe")
        tracks = [replace(track, sync_calibration=payload, time_shift_ms=int(calibration[0][1]))
                  if track.track_type == "subtitle" else track for track in inputs]
        output = tmp_path / f"{mode}-{backend}.mkv"
        state = wait_task(RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe",
                                        sync_rewrite_enabled=rewrite).run(RemuxConfig(
            sources=[SourceInput(path=source, file_index=0, tracks=tracks)], output=output,
            track_order=[(0, track.mkv_tid, track.entry_id) for track in tracks], keep_chapters=False,
            mux_backend=backend, work_dir=tmp_path / f"work-{mode}-{backend}", sync_mode=mode)), timeout=180.0)
        assert state["failed"] is None, state["failed"]
        assert _first_packets(output)[0] == pytest.approx(0.0, abs=0.002), backend
        assert _subtitle_times(output) == pytest.approx(expected, abs=0.002), backend


def _late_cluster_cue(path: Path, track_scale: float = 1.0) -> Path:
    """Son PCM à 2 s ; réplique à 0,1 s portée par le Cluster horodaté à 2,1 s (horodatage relatif négatif), suivie
    d'une à 4 s : FFprobe n'annonce pas la première comme départ de la piste."""
    import struct

    from core.matroska.ebml import ascii_element, element, uint_element
    from core.matroska.ids import (
        AUDIO_ID, BIT_DEPTH_ID, BLOCK_DURATION_ID, BLOCK_GROUP_ID, BLOCK_ID, CHANNELS_ID, CLUSTER_ID, CODEC_ID_ID,
        DOC_TYPE_ID, DOC_TYPE_READ_VERSION_ID, DOC_TYPE_VERSION_ID, EBML_HEADER_ID, INFO_ID, SAMPLING_FREQUENCY_ID,
        SEGMENT_ID, SIMPLE_BLOCK_ID, TIMESTAMP_ID, TIMESTAMP_SCALE_ID, TRACK_ENTRY_ID, TRACK_NUMBER_ID,
        TRACK_TIMESTAMP_SCALE_ID, TRACK_TYPE_ID, TRACK_UID_ID, TRACKS_ID,
    )

    def head(number: int, relative: int, flags: int) -> bytes:
        return bytes([0x80 | number]) + relative.to_bytes(2, "big", signed=True) + bytes([flags])

    def pcm(relative: int = 0) -> bytes:
        return element(SIMPLE_BLOCK_ID, head(1, relative, 0x80) + bytes(9600))  # 100 ms, 48 kHz mono s16

    def cue(relative: int, text: bytes, duration: int) -> bytes:
        return element(BLOCK_GROUP_ID, element(BLOCK_ID, head(2, relative, 0) + text)
                       + uint_element(BLOCK_DURATION_ID, duration))

    tracks = (element(TRACK_ENTRY_ID, uint_element(TRACK_NUMBER_ID, 1) + uint_element(TRACK_UID_ID, 1)
                      + uint_element(TRACK_TYPE_ID, 2) + ascii_element(CODEC_ID_ID, "A_PCM/INT/LIT")
                      + element(AUDIO_ID, element(SAMPLING_FREQUENCY_ID, struct.pack(">d", 48000.0))
                                + uint_element(CHANNELS_ID, 1) + uint_element(BIT_DEPTH_ID, 16)))
              + element(TRACK_ENTRY_ID, uint_element(TRACK_NUMBER_ID, 2) + uint_element(TRACK_UID_ID, 2)
                        + uint_element(TRACK_TYPE_ID, 17) + ascii_element(CODEC_ID_ID, "S_TEXT/UTF8")
                        # TrackTimestampScale (Matroska v3) : horodatage relatif des blocs multiplié.
                        + (element(TRACK_TIMESTAMP_SCALE_ID, struct.pack(">d", track_scale))
                           if track_scale != 1.0 else b"")))
    clusters = (element(CLUSTER_ID, uint_element(TIMESTAMP_ID, 2000) + pcm())
                + element(CLUSTER_ID, uint_element(TIMESTAMP_ID, 2100) + cue(round(-2000 / track_scale), b"Avance", 500)
                          + pcm())
                + element(CLUSTER_ID, uint_element(TIMESTAMP_ID, 4000) + cue(0, b"Suite", 400) + pcm()))
    header = element(EBML_HEADER_ID, ascii_element(DOC_TYPE_ID, "matroska")
                     + uint_element(DOC_TYPE_VERSION_ID, 3 if track_scale != 1.0 else 4)
                     + uint_element(DOC_TYPE_READ_VERSION_ID, 2))
    path.write_bytes(header + SEGMENT_ID + b"\x01\xff\xff\xff\xff\xff\xff\xff"
                     + element(INFO_ID, uint_element(TIMESTAMP_SCALE_ID, 1_000_000)) + element(TRACKS_ID, tracks)
                     + clusters)
    return path


@pytest.mark.parametrize("track_scale", [1.0, 2.0])
@pytest.mark.parametrize(("mode", "rewrite"), [("container", True), ("physical", False)])
def test_an_early_cue_in_a_later_cluster_sets_the_extraction_base(
        tmp_path: Path, mode: str, rewrite: bool, track_scale: float) -> None:
    """Départ de piste de FFprobe postérieur à la première réplique : base tirée des blocs (TrackTimestampScale
    compris), répliques à 0,6 s et 4,5 s avec +2,5 s (sinon la première passait sous zéro et FFmpeg décalait toute
    la piste)."""
    source = _late_cluster_cue(tmp_path / "relative.mkv", track_scale)
    for backend in ("ffmpeg", "native"):
        inputs = tracks_from_file_info(FileInspector().inspect(source), file_id="relative")
        tracks = [replace(track, time_shift_ms=2500) if track.track_type == "subtitle" else track for track in inputs]
        output = tmp_path / f"{mode}-{backend}.mkv"
        state = wait_task(RemuxWorkflow(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe",
                                        sync_rewrite_enabled=rewrite).run(RemuxConfig(
            sources=[SourceInput(path=source, file_index=0, tracks=tracks)], output=output,
            track_order=[(0, track.mkv_tid, track.entry_id) for track in tracks], keep_chapters=False,
            mux_backend=backend, work_dir=tmp_path / f"work-{mode}-{backend}", sync_mode=mode)), timeout=180.0)
        assert state["failed"] is None, state["failed"]
        assert _first_packets(output)[0] == pytest.approx(0.0, abs=0.002), backend
        assert _subtitle_times(output) == pytest.approx([0.6, 4.5], abs=0.002), backend
