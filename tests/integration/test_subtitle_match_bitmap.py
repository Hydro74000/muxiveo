"""Appariement de pistes image réelles (lot B9) : ``.sup`` et MKV lus par le magasin, empreintes, mise en page."""
from __future__ import annotations

import random
import shutil
import subprocess
from pathlib import Path

import pytest

from core.workflows.subtitle_sync_scan import SubtitleSyncScanner
from tests.test_subtitles_pgs import clear, show, sup

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                                reason="ffmpeg/ffprobe requis")

WORDS = ("je tu il nous vous maison voiture partir venir demain hier jamais toujours pourquoi capitaine docteur "
         "Paris Londres argent mission planète soleil lune nuit jour vite écoute regarde attends porte").split()


def _glyphs(text: str, rng: random.Random, alphabet: dict[str, list[list[int]]]) -> list[list[int]]:
    """Ligne « écrite » : un motif de 24 × 9 pixels par caractère (le même pour un même caractère), espace de 8."""
    rows: list[list[int]] = [[] for _ in range(24)]
    for char in text:
        if char == " ":
            pattern = [[0] * 8 for _ in range(24)]
        else:
            pattern = alphabet.setdefault(char, [[1 if rng.random() < 0.45 else 0 for _ in range(9)] + [0, 0]
                                                 for _ in range(24)])
        for row, part in zip(rows, pattern):
            row.extend(part)
    return rows


def _image(lines: tuple[str, ...], rng: random.Random, alphabet) -> list[list[int]]:
    blocks = [_glyphs(line, rng, alphabet) for line in lines]
    width = max(len(block[0]) for block in blocks)
    rows: list[list[int]] = []
    for block in blocks:
        rows += [row + [0] * (width - len(row)) for row in block] + [[0] * width for _ in range(10)]
    return rows[:-10]


def _film(count: int, seed: int = 2):
    """Répliques ``(début s, fin s, lignes)`` : textes aléatoires, durées et écarts variés."""
    rng = random.Random(seed)
    cues, t = [], 5.0
    for _ in range(count):
        duration = rng.uniform(1.0, 3.5)
        lines = tuple(" ".join(rng.sample(WORDS, rng.randint(2, 5))) for _ in range(1 if rng.random() < 0.6 else 2))
        cues.append((t, t + duration, lines))
        t += duration + rng.uniform(0.4, 5.0)
    return cues


def _sup(path: Path, film, *, shift_s: float = 0.0, x: int = 200, final_clear: bool = True) -> Path:
    rng, alphabet = random.Random(11), {}
    sets = []
    for index, (start, stop, lines) in enumerate(film):
        sets.append((start + shift_s, show(_image(lines, rng, alphabet), x=x, y=880)))
        if final_clear or index < len(film) - 1:
            sets.append((stop + shift_s, clear()))
    path.write_bytes(sup(*sets))
    return path


def _mkv(path: Path, film, **kwargs) -> Path:
    """MKV : vidéo depuis 0 et piste PGS à ses instants (``-copyts``) : axe source = temps du fichier (un ``.sup``
    seul est lu, comme par FFmpeg, depuis son premier PTS)."""
    sup_path = _sup(path.with_suffix(".sup"), film, **kwargs)
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=64x64:r=5:d=1", "-copyts", "-i",
                    str(sup_path), "-map", "0:v", "-map", "1:s", "-c:v", "ffv1", "-c:s", "copy", str(path)],
                   check=True, timeout=120)
    return path


def _srt(path: Path, film, *, shift_s: float = 0.0) -> Path:
    def stamp(value: float) -> str:
        ms = round(value * 1000)
        return f"{ms // 3_600_000:02d}:{ms // 60_000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"

    blocks = [f"{rank}\n{stamp(start + shift_s)} --> {stamp(stop + shift_s)}\n" + "\n".join(lines) + "\n"
              for rank, (start, stop, lines) in enumerate(film, 1)]
    path.write_text("\n".join(blocks), encoding="utf-8")
    return path


def test_two_masters_placed_differently_pair_by_image(tmp_path) -> None:
    film = _film(80)
    reference = _mkv(tmp_path / "ref.mkv", film)
    target = _mkv(tmp_path / "tgt.mkv", film, shift_s=1.5, x=237)  # autre placement : autres clés d'image
    measurement = SubtitleSyncScanner().measure(reference, None, target, None)
    assert measurement.method == "image"
    assert [segment.shift_ms for segment in measurement.calibration.segments] == [-1500.0]
    assert len(measurement.pairs) >= 0.95 * len(film)
    assert all(pair.reference_ids[0][1] == pair.target_ids[0][1] for pair in measurement.pairs)


def test_pgs_reference_and_srt_target_pair_by_layout(tmp_path) -> None:
    film = _film(80, seed=3)
    measurement = SubtitleSyncScanner().measure(_mkv(tmp_path / "ref.mkv", film), None,
                                                _srt(tmp_path / "tgt.srt", film, shift_s=-0.8), None)
    assert measurement.method == "layout"
    assert [segment.shift_ms for segment in measurement.calibration.segments] == [800.0]
    assert len(measurement.pairs) >= 0.9 * len(film)


def test_standalone_sup_is_measured_on_its_own_axis(tmp_path) -> None:
    """``.sup`` seul : axe depuis son premier PTS (7 s ici) ; piste d'un MKV désignée par son sélecteur."""
    film = _film(60, seed=4)
    mkv = _mkv(tmp_path / "film.mkv", film)
    target = _sup(tmp_path / "tgt.sup", film, shift_s=2.0, x=150)
    measurement = SubtitleSyncScanner().measure(mkv, "0:s:0", target, None)
    assert measurement.method == "image"
    segments = measurement.calibration.segments  # .sup à 90 kHz face au MKV à 1 ms : médiane à 1 ms près
    assert len(segments) == 1 and abs(segments[0].shift_ms - 5000.0) <= 1.0
    comparison = SubtitleSyncScanner().compare(mkv, "0:s:0", target, None, measurement.calibration)
    assert comparison.method == "image" and len(comparison.pairs) >= 0.95 * len(film)


def test_short_sup_without_final_clear_falls_back_on_its_state_activity(tmp_path) -> None:
    """Trop peu d'images pour l'appariement : corrélation de l'activité des états (dernier état ouvert : fin finie)."""
    film = _film(9, seed=5)
    reference = _mkv(tmp_path / "ref.mkv", film, final_clear=False)
    target = _mkv(tmp_path / "tgt.mkv", film, shift_s=0.6, x=260, final_clear=False)
    measurement = SubtitleSyncScanner().measure(reference, None, target, None)
    assert measurement.method == "correlation"
    assert abs(measurement.calibration.segments[0].shift_ms + 600) <= 20
