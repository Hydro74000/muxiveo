"""Espace de la préparation P7 : estimation par étape et par volume avant la passe, contrôles juste-à-temps.

Parts des flux et nombre de débuts de PES mesurés sur des fenêtres réparties du clip (lecture bornée, annulable) :
volumes des pistes, puis relevés (indépendant, débuts de PES du filtre, unités audio, ``framecrc`` texte et
binaire) d'après les PES et paquets attendus. Relevés comptés de la passe jusqu'à la fin de l'écriture confirmée,
référence PGS jusqu'à sa dernière utilisation. Pic ordinaire : réécriture (``playlist.mkv`` + ``combined.hevc`` +
``p7.mkv``).
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from shutil import disk_usage
import time
from typing import Callable

import numpy as np

from core.bluray_p7.clip import M2TS_PACKET, EligibleClip

MARGIN_BYTES = 64 * 1024 * 1024
#: Part de l'estimation initiale en deçà de laquelle un manque n'est pas certain.
ESTIMATE_UNCERTAINTY = 0.1
#: Attente de l'espace rendu par les suppressions avant un refus.
RELEASE_WAIT_S = 30.0
#: Fenêtres échantillonnées (paquets chacune) : ≈ 96 Mio lus sur un film.
_SAMPLES = 96
_SAMPLE_PACKETS = 5461
#: Octets par PES relevé (enregistrement), par début de PES consigné, par paquet FFmpeg (ligne texte + binaire).
_RECORD = 50
_PUSI = 19
_CRC_LINE = 140
#: Paquets FFmpeg par PES audio découpé (TrueHD : ≈ 30 unités d'accès par PES) et octets d'unités relevées.
_AUDIO_SPLIT = 32
_UNIT_BYTES = 8


class InsufficientSpace(RuntimeError):
    """Espace de travail insuffisant pour préparer la vidéo Dolby Vision."""


@dataclass(frozen=True)
class SpaceEstimate:
    base: int
    enhancement: int
    retained: int
    surveys: int
    pgs_reference: int
    steps: dict[str, int]

    @property
    def peak(self) -> int:
        return max(self.steps.values())


def sample_clip(clip: EligibleClip, pids: set[int], cancelled: Callable[[], bool] | None = None
                ) -> tuple[dict[int, float], dict[int, float]]:
    """Part des paquets et débuts de PES par paquet du clip, pour chaque PID de ``pids`` (fenêtres réparties)."""
    from core.runner import TaskCancelledError

    total = clip.source_packets
    counts = {pid: 0 for pid in pids}
    starts = {pid: 0 for pid in pids}
    sampled = 0
    with clip.m2ts.open("rb") as handle:
        for rank in range(_SAMPLES):
            if cancelled is not None and cancelled():
                raise TaskCancelledError()
            first = (total - _SAMPLE_PACKETS) * rank // max(1, _SAMPLES - 1) if total > _SAMPLE_PACKETS else 0
            handle.seek(max(0, first) * M2TS_PACKET)
            data = handle.read(_SAMPLE_PACKETS * M2TS_PACKET)
            expected = min(_SAMPLE_PACKETS, total - max(0, first)) * M2TS_PACKET
            if len(data) != expected:
                raise OSError(f"lecture courte du clip ({len(data)} octets pour {expected})")
            rows = np.frombuffer(data[:len(data) - len(data) % M2TS_PACKET], dtype=np.uint8).reshape(-1, M2TS_PACKET)
            if not rows.size:
                break
            pid = ((rows[:, 5].astype(np.int32) & 0x1F) << 8) | rows[:, 6]
            unit = (rows[:, 5] & 0x40) != 0
            for value in pids:
                mask = pid == value
                counts[value] += int(mask.sum())
                starts[value] += int((mask & unit).sum())
            sampled += len(rows)
            if total <= _SAMPLE_PACKETS:
                break
    sampled = max(1, sampled)
    return ({pid: count / sampled for pid, count in counts.items()},
            {pid: count / sampled for pid, count in starts.items()})


def estimate(clip: EligibleClip, *, base_pid: int, enhancement_pid: int, retained_pids: set[int], raw_base: bool,
             pgs_pids: set[int], split_pids: set[int], filter_pids: set[int], keep_enhancement: bool = False,
             cancelled: Callable[[], bool] | None = None, layers_only: bool = False,
             keep_enhancement_hevc: bool = False) -> SpaceEstimate:
    """Besoin d'espace de chaque étape (octets) ; échec de lecture du clip : ``InsufficientSpace`` explicite."""
    size = clip.size_bytes
    packets = clip.source_packets
    try:
        shares, starts = sample_clip(clip, {base_pid, enhancement_pid, *retained_pids, *filter_pids}, cancelled)
    except OSError as exc:
        raise InsufficientSpace(f"Clip Blu-ray illisible pour estimer l'espace nécessaire : {exc}") from exc

    def volume(pids: set[int]) -> int:
        return round(size * sum(shares.get(pid, 0.0) for pid in pids))

    def pes(pids: set[int]) -> int:
        return round(packets * sum(starts.get(pid, 0.0) for pid in pids)) + len(pids)

    base, enhancement, retained = volume({base_pid}), volume({enhancement_pid}), volume(retained_pids)
    pgs = volume(pgs_pids) + 1024 * 1024
    surveyed = {base_pid, enhancement_pid, *retained_pids}
    split = pes(split_pids)
    ffmpeg_packets = pes(surveyed) + split * (_AUDIO_SPLIT - 1)
    surveys = pes(surveyed) * _RECORD + pes(filter_pids) * _PUSI + split * _AUDIO_SPLIT * _UNIT_BYTES \
        + ffmpeg_packets * _CRC_LINE
    playlist = base + retained + (base if raw_base else 0)
    combined = base + enhancement
    steps = {
        "passe": playlist + enhancement + surveys + pgs,
        "annexe B": playlist + enhancement + base + enhancement + surveys + pgs,
        "dovi_tool mux": playlist + (enhancement if keep_enhancement else 0) + base + enhancement + combined
        + surveys + pgs,
        # EL gardées : Matroska de la passe (``keep_enhancement``) et annexe B (``keep_enhancement_hevc``), chacune.
        "réécriture": playlist + (enhancement if keep_enhancement else 0) + (enhancement if keep_enhancement_hevc
                                                                            else 0) + combined + (combined + retained
                                                                                         + (base if raw_base else 0))
        + surveys + pgs,
    }
    if layers_only:  # mode léger : ni mux P7 ni réécriture
        steps = {name: value for name, value in steps.items() if name in ("passe", "annexe B")}
    steps = {name: value + max(value // 100, MARGIN_BYTES) for name, value in steps.items()}
    return SpaceEstimate(base, enhancement, retained, surveys, pgs, steps)


def check_estimate(work_dir: Path, estimated: SpaceEstimate) -> str | None:
    """Avant la passe : refus si le manque dépasse l'incertitude de l'estimation (échantillonnage et marges) ; place
    juste : avertissement rendu, les contrôles de chaque étape trancheront sur les tailles réelles."""
    free = disk_usage(work_dir).free
    if free < estimated.peak * (1 - ESTIMATE_UNCERTAINTY):
        raise InsufficientSpace(_shortage("préparation complète", estimated.peak, free))
    if free < estimated.peak:
        return (f"Espace de travail juste pour préparer la vidéo Dolby Vision : environ {estimated.peak / 1024**3:.1f} Gio "
                f"nécessaires, {free / 1024**3:.1f} Gio libres.")
    return None


def _shortage(what: str, needed: int, free: int) -> str:
    return (f"Espace de travail insuffisant pour préparer la vidéo Dolby Vision ({what}) : "
            f"{needed / 1024**3:.1f} Gio nécessaires, {free / 1024**3:.1f} Gio libres.")


def require_space(work_dir: Path, needed: int, what: str, *, cancelled: Callable[[], bool] | None = None) -> None:
    """Contrôle juste-à-temps sur le volume du dossier de travail ; l'espace d'un gros fichier tout juste supprimé peut
    mettre quelques secondes à être rendu (btrfs) : attente bornée avant de refuser."""
    from core.runner import TaskCancelledError

    deadline = time.monotonic() + RELEASE_WAIT_S
    while True:
        free = disk_usage(work_dir).free
        if cancelled is not None and cancelled():  # prioritaire, que la place soit revenue ou non
            raise TaskCancelledError()
        if free >= needed or time.monotonic() >= deadline:
            break
        time.sleep(0.5)
    if free < needed:
        raise InsufficientSpace(_shortage(what, needed, free))
