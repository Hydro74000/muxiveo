"""Helpers de génération de fichiers médias synthétiques via ffmpeg lavfi.

Génère à la volée des conteneurs minimaux (1 seconde) pour tester les
workflows sans avoir à embarquer de fichiers binaires dans le repo.
"""
from __future__ import annotations

import json
import struct
import subprocess
import time
from pathlib import Path

from PySide6.QtCore import QCoreApplication, Qt


# ---------------------------------------------------------------------------
# Génération ffmpeg
# ---------------------------------------------------------------------------

def _run_ffmpeg(args: list[str]) -> None:
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", *args],
        check=True,
    )


def delay_mp4(path: Path, seconds: float) -> None:
    """Fait commencer un MP4 (``moov`` en fin de fichier) à ``seconds`` : montage vide en tête de chaque piste.

    FFmpeg master (28/12/2026) n'écrit plus de départ commun à toutes les pistes (``-output_ts_offset`` sans effet).
    """
    data = path.read_bytes()

    def boxes(body: bytes) -> list[tuple[bytes, bytes]]:
        found, at = [], 0
        while at < len(body):
            size, kind = struct.unpack_from(">I4s", body, at)
            assert 8 <= size <= len(body) - at, "boîte MP4 à taille étendue ou tronquée"
            found.append((kind, body[at + 8:at + size]))
            at += size
        return found

    def box(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I4s", 8 + len(body), kind) + body

    def track(body: bytes, duration: int) -> bytes:
        children = boxes(body)
        kinds = [kind for kind, _content in children]
        header, entries = b"\0" * 4, struct.pack(">IiHH", 0, 0, 1, 0)
        if b"edts" in kinds:
            ((_kind, content),) = boxes(children.pop(kinds.index(b"edts"))[1])
            header, entries = content[:4], content[8:]
        assert header == b"\0" * 4, "liste de montage en version 0 attendue"
        edits = struct.pack(">IiHH", duration, -1, 1, 0) + entries
        elst = box(b"elst", header + struct.pack(">I", len(edits) // 12) + edits)
        children.insert(kinds.index(b"tkhd") + 1, (b"edts", elst))
        return b"".join(box(kind, content) for kind, content in children)

    top = boxes(data)
    assert top[-1][0] == b"moov", "index attendu en fin de fichier"
    movie = boxes(top[-1][1])
    header = dict(movie)[b"mvhd"]
    assert header[0] == 0
    duration = round(seconds * struct.unpack_from(">I", header, 12)[0])
    moov = b"".join(box(kind, track(content, duration) if kind == b"trak" else content) for kind, content in movie)
    path.write_bytes(data[:len(data) - 8 - len(top[-1][1])] + box(b"moov", moov))


def make_av_container(
    path: Path,
    *,
    vcodec: str = "libx264",
    acodec: str = "aac",
    duration: float = 1.0,
    pix_fmt: str = "yuv420p",
) -> None:
    """Crée un fichier A/V minimal (video testsrc + sine audio).

    Le conteneur est déterminé par l'extension de ``path``.
    """
    _run_ffmpeg([
        "-f", "lavfi", "-i", "testsrc=size=320x180:rate=25",
        "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000",
        "-t", str(duration),
        "-c:v", vcodec,
        "-pix_fmt", pix_fmt,
        "-c:a", acodec,
        "-shortest",
        "-y",
        str(path),
    ])


def make_mkv_with_srt(path: Path, duration: float = 1.0) -> None:
    """MKV contenant video + audio + une piste srt (subrip)."""
    srt = path.with_suffix(".srt")
    srt.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nhello\n",
        encoding="utf-8",
    )
    _run_ffmpeg([
        "-f", "lavfi", "-i", "testsrc=size=320x180:rate=25",
        "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000",
        "-i", str(srt),
        "-t", str(duration),
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-c:s", "srt",
        "-shortest",
        "-y",
        str(path),
    ])


def make_multi_video_mkv(
    path: Path,
    *,
    videos: list[tuple[int, int, str]] | None = None,
    duration: float = 0.6,
) -> None:
    """Crée un MKV avec plusieurs pistes vidéo distinguables par résolution.

    ``videos`` contient des tuples ``(width, height, color)``. Les index ffprobe
    Matroska restent stables : première vidéo = 0, deuxième vidéo = 1, etc.
    """
    specs = videos or [(64, 48, "red"), (96, 72, "blue")]
    args: list[str] = []
    maps: list[str] = []
    for input_idx, (width, height, color) in enumerate(specs):
        args.extend([
            "-f", "lavfi",
            "-i", f"color=c={color}:s={width}x{height}:r=5:d={duration}",
        ])
        maps.extend(["-map", f"{input_idx}:v:0"])
    _run_ffmpeg([
        *args,
        *maps,
        "-c:v", "libx264",
        "-pix_fmt", "yuv420p",
        "-preset", "ultrafast",
        "-crf", "35",
        "-y",
        str(path),
    ])


def make_mp4_with_mov_text(path: Path, duration: float = 1.0) -> None:
    """MP4 contenant video + audio + une piste mov_text.

    mov_text est le format de sous-titre natif des conteneurs MP4/MOV et
    nécessite conversion vers srt lors d'un remux vers MKV.
    """
    srt = path.with_suffix(".srt")
    srt.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nhello mov_text\n",
        encoding="utf-8",
    )
    _run_ffmpeg([
        "-f", "lavfi", "-i", "testsrc=size=320x180:rate=25",
        "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000",
        "-i", str(srt),
        "-t", str(duration),
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-c:s", "mov_text",
        "-shortest",
        "-y",
        str(path),
    ])


# ---------------------------------------------------------------------------
# ffprobe
# ---------------------------------------------------------------------------

def ffprobe_json(path: Path) -> dict:
    result = subprocess.run(
        [
            "ffprobe",
            "-v", "quiet",
            "-print_format", "json",
            "-show_format",
            "-show_streams",
            str(path),
        ],
        capture_output=True,
        check=True,
        text=True,
    )
    return json.loads(result.stdout or "{}")


def streams_of_type(probe: dict, codec_type: str) -> list[dict]:
    return [
        s for s in probe.get("streams", [])
        if s.get("codec_type") == codec_type
    ]


# ---------------------------------------------------------------------------
# Exécution de TaskSignals dans un test
# ---------------------------------------------------------------------------

def wait_task(signals, timeout: float = 30.0) -> dict:
    """Attend la fin d'un workflow Qt via TaskSignals, retourne l'état."""
    app = QCoreApplication.instance()
    assert app is not None, "Q(Core)Application non initialisée"
    state: dict = {
        "finished": None,
        "failed": None,
        "cancelled": False,
        "progress": [],
    }
    done = {"value": False}

    signals.progress.connect(
        lambda msg: state["progress"].append(msg),
        Qt.ConnectionType.QueuedConnection,
    )

    def on_finished(res) -> None:
        state["finished"] = res
        done["value"] = True

    def on_failed(msg, exc) -> None:
        state["failed"] = (msg, exc)
        done["value"] = True

    def on_cancelled() -> None:
        state["cancelled"] = True
        done["value"] = True

    signals.connect_terminal(finished=on_finished, failed=on_failed, cancelled=on_cancelled)

    deadline = time.monotonic() + timeout
    while not done["value"] and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)

    return state
