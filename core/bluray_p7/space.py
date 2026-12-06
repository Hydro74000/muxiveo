"""Espace de la préparation P7 : estimation par étape et par volume avant la passe, contrôles juste-à-temps.

Parts des flux mesurées sur des fenêtres réparties du clip (PID retenus compris), majorées par la taille des
paquets ; relevés (indépendant et FFmpeg) comptés de la passe jusqu'à la fin de la réécriture, référence PGS
jusqu'à sa dernière utilisation. Pic ordinaire : réécriture (``playlist.mkv`` + ``combined.hevc`` + ``p7.mkv``).
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from shutil import disk_usage
from typing import Callable

from core.bluray_dovi import _layer_share
from core.bluray_p7.clip import EligibleClip

#: Relevés écrits par la passe (mesuré : ≈ 0,5 % du clip sur un titre UHD) : majorant de 1 %.
SURVEY_SHARE = 0.01
MARGIN_BYTES = 64 * 1024 * 1024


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


def estimate(clip: EligibleClip, *, base_pid: int, enhancement_pid: int, retained_pids: set[int], raw_base: bool,
             pgs_pids: set[int], keep_enhancement: bool = False,
             cancelled: Callable[[], bool] | None = None) -> SpaceEstimate:
    """Besoin d'espace de chaque étape (octets) ; échec de lecture du clip : ``InsufficientSpace`` explicite."""
    size = clip.size_bytes
    try:
        shares = {}
        for key, pids in (("base", {base_pid}), ("enhancement", {enhancement_pid}), ("retained", retained_pids),
                          ("pgs", pgs_pids)):
            if cancelled is not None and cancelled():
                from core.runner import TaskCancelledError

                raise TaskCancelledError()
            shares[key] = _layer_share(clip.m2ts, pids, 0, size) if pids else 0.0
    except OSError as exc:
        raise InsufficientSpace(f"Clip Blu-ray illisible pour estimer l'espace nécessaire : {exc}") from exc
    base = round(size * shares["base"])
    enhancement = round(size * shares["enhancement"])
    retained = round(size * shares["retained"])
    pgs = round(size * shares["pgs"]) + 1024 * 1024
    surveys = round(size * SURVEY_SHARE)
    playlist = base + retained + (base if raw_base else 0)
    combined = base + enhancement
    steps = {
        "passe": playlist + enhancement + surveys + pgs,
        "annexe B": playlist + enhancement + base + enhancement + surveys + pgs,
        "dovi_tool mux": playlist + (enhancement if keep_enhancement else 0) + base + enhancement + combined
        + surveys + pgs,
        "réécriture": playlist + (enhancement if keep_enhancement else 0) + combined + (combined + retained
                                                                                         + (base if raw_base else 0))
        + surveys + pgs,
    }
    steps = {name: value + max(value // 100, MARGIN_BYTES) for name, value in steps.items()}
    return SpaceEstimate(base, enhancement, retained, surveys, pgs, steps)


def require_space(work_dir: Path, needed: int, what: str) -> None:
    """Contrôle juste-à-temps sur le volume du dossier de travail."""
    free = disk_usage(work_dir).free
    if free < needed:
        raise InsufficientSpace(
            f"Espace de travail insuffisant pour préparer la vidéo Dolby Vision ({what}) : "
            f"{needed / 1024**3:.1f} Gio nécessaires, {free / 1024**3:.1f} Gio libres.")
