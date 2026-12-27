"""Espace disque d'un encodage : prévision par volume, contrôle avant chaque grosse écriture.

La prévision (:func:`storage_forecast`) informe seulement : elle additionne les fichiers présents ensemble à chaque
étape. :class:`WriteSpace` arrête une écriture dont la taille est connue et dépasse la place libre ; une taille
estimée ne donne qu'un avertissement.
"""
from __future__ import annotations

import os
import re
import shutil
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from core.i18n import translate_text
from core.runner import TaskCancelledError
from core.workflows.encode.models import EncodeError
from core.workflows.merge_dovi_storage import (
    StoragePhase, StorageRequirement, format_bytes, storage_margin, storage_requirement,
)

#: Part d'un fichier produit qui peut manquer face à sa source (en-têtes de blocs, codes de début ; plancher : l'habillage
#: Matroska pèse plus sur une vidéo légère) : jamais de refus pour une écriture qui tiendrait de justesse.
_KNOWN_SIZE_TOLERANCE = 0.01
_KNOWN_SIZE_TOLERANCE_BYTES = 16 * 1024 ** 2
#: Attente de l'espace rendu par une suppression (btrfs) avant un refus.
RELEASE_WAIT_S = 30.0
_DISK_FULL = re.compile(
    r"no space left on device|not enough (?:disk )?space|espace insuffisant sur le disque|quota exceeded"
    r"|os error (?:28|112|122)\b|\[errno (?:28|122)\]", re.IGNORECASE)


# ── Prévision ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class TrackStorage:
    """Écritures d'une piste vidéo dans le dossier de travail (octets)."""

    #: Flux vidéo de sortie de la piste.
    encoded: int
    #: Flux vidéo de la source.
    source: int
    #: ``direct`` (aucun fichier intermédiaire), ``video`` (vidéo seule, puis assemblage), ``inject`` (vidéo, Annex B
    #: et flux injectés), ``normalize`` (copie convertie en P8.1), ``nvencc`` (artefact, réécrit si ``rewritten``).
    route: str
    rewritten: bool = False


def _track_stages(track: TrackStorage) -> tuple[tuple[tuple[str, int], ...], int]:
    """Étapes d'une piste (nom, octets présents ensemble) et octets gardés jusqu'à l'assemblage."""
    video, source = track.encoded, track.source
    if track.route == "direct":
        return (), 0
    stages: list[tuple[str, int]] = []
    if track.route == "normalize":
        # Flux converti ; copie de la piste, puis flux injecté, à côté de lui.
        stages += [("conversion en P8.1", source), ("injection des métadonnées", 2 * source)]
        return tuple(stages), source
    stages.append(("encodage", video))
    if track.route == "inject":
        stages.append(("injection des métadonnées", 2 * video))
    elif track.route == "nvencc" and track.rewritten:
        stages.append(("injection des métadonnées", 3 * video))
    return tuple(stages), video


def storage_phases(
    tracks: Sequence[TrackStorage],
    *,
    output_bytes: int,
    prepared_bytes: int = 0,
    kept_bytes: int = 0,
    assembly_bytes: int = 0,
    parallel: int = 1,
) -> tuple[StoragePhase, ...]:
    """Étapes du job. ``prepared_bytes`` : pic de la préparation d'un Blu-ray ; ``kept_bytes`` : ce qu'elle laisse
    jusqu'à la fin ; ``assembly_bytes`` : sources recopiées et audio encodé écrits pour l'assemblage."""
    phases = [StoragePhase(translate_text("préparation du Blu-ray"), prepared_bytes)] if prepared_bytes else []
    planned = [_track_stages(track) for track in tracks]
    residual = sum(rest for _stages, rest in planned)
    # Pistes préparées ensemble : les plus gros pics s'ajoutent à ce que laissent les autres.
    peaks = sorted(((max((size for _name, size in stages), default=0) - rest, stages) for stages, rest in planned),
                   key=lambda item: item[0], reverse=True)
    extra = sum(max(0, peak) for peak, _stages in peaks[:max(1, parallel)])
    if any(stages for _peak, stages in peaks):
        name = max(peaks[0][1], key=lambda stage: stage[1], default=("encodage", 0))[0]
        phases.append(StoragePhase(translate_text(name), kept_bytes + residual + extra))
    phases.append(StoragePhase(translate_text("écriture de la sortie"), kept_bytes + residual + assembly_bytes,
                               output_bytes))
    return tuple(phases)


@dataclass(frozen=True)
class StorageForecast:
    """Besoin par volume d'un job ; ``estimated`` : débit de sortie non fixé (qualité constante) ou inconnu."""

    requirement: StorageRequirement
    estimated: bool
    work_dir: Path
    output_dir: Path

    def report(self, log: Callable[[str, str], None]) -> None:
        """Une ligne au journal par volume, un avertissement si la place libre est inférieure au besoin."""
        need = self.requirement
        rows = [(self.work_dir, need.work_bytes, "dossier de travail et sortie" if need.same_volume
                 else "dossier de travail", need.peak_phase)]
        if not need.same_volume:
            rows.append((self.output_dir, need.output_bytes, "sortie", translate_text("écriture de la sortie")))
        for directory, needed, label, phase in rows:
            if needed <= 0:
                continue
            free = free_bytes(directory)
            values = {"label": translate_text(label), "directory": str(directory), "needed": format_bytes(needed),
                      "phase": phase, "free": format_bytes(free)}
            if self.estimated:
                message = translate_text("Espace disque ({label}, {directory}) : jusqu'à ≈ {needed} estimés "
                                         "({phase}), {free} libres.", **values)
            else:
                message = translate_text("Espace disque ({label}, {directory}) : jusqu'à ≈ {needed} "
                                         "({phase}), {free} libres.", **values)
            log("INFO", message)
            if free < needed:
                log("WARN", translate_text(
                    "Place peut-être insuffisante dans {directory} : libérer de l'espace ou choisir un autre "
                    "dossier. L'encodage est lancé quand même et s'arrêtera avant une écriture impossible.",
                    directory=directory))


def storage_forecast(phases: tuple[StoragePhase, ...], *, estimated: bool, work_dir: Path,
                     output_dir: Path) -> StorageForecast:
    if not any(phase.work_bytes for phase in phases):  # sortie directe : aucun fichier de travail
        peak = max(phases, key=lambda phase: phase.output_bytes)
        needed = peak.output_bytes + storage_margin(peak.output_bytes)
        return StorageForecast(StorageRequirement(phases, False, 0, needed, peak.label), estimated, work_dir, output_dir)
    same = volume_key(work_dir) == volume_key(output_dir)
    return StorageForecast(storage_requirement(phases, same_volume=same), estimated, work_dir, output_dir)


# ── Volumes ──────────────────────────────────────────────────────────────────


def _existing(path: Path) -> Path:
    path = Path(path).absolute()
    while not path.exists() and path.parent != path:
        path = path.parent
    return path


def free_bytes(path: Path) -> int:
    return int(shutil.disk_usage(_existing(path)).free)


def volume_key(path: Path) -> object:
    """Identité du volume : les sous-volumes btrfs d'un même disque partagent leur place libre malgré un ``st_dev``
    différent."""
    existing = _existing(path)
    try:
        device = os.stat(existing).st_dev
    except OSError:
        return str(existing.anchor)
    try:
        mounts = Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="surrogateescape").splitlines()
        resolved = existing.resolve()
    except OSError:
        return device
    best: tuple[int, list[str]] = (-1, [])
    for line in mounts:
        fields, _, tail = line.partition(" - ")
        columns = fields.split()
        if len(columns) < 5:
            continue
        point = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), columns[4])
        # Dernier montage du même point : celui qui est visible.
        if resolved.is_relative_to(point) and len(point) >= best[0]:
            best = (len(point), tail.split())
    kind = best[1]
    return kind[1] if len(kind) >= 2 and kind[0] == "btrfs" else device


# ── Contrôle avant écriture ──────────────────────────────────────────────────


@dataclass(frozen=True)
class _Pending:
    volume: object
    size: int
    estimated: bool


class WriteSpace:
    """Place libre d'un job, écritures simultanées comprises (pistes préparées en parallèle)."""

    def __init__(self, *, cancelled: Callable[[], bool], warn: Callable[[str], None]) -> None:
        self._cancelled = cancelled
        self._warn = warn
        self._lock = threading.Lock()
        self._pending: dict[Path, _Pending] = {}

    @contextmanager
    def writing(self, target: Path, size: int, *, estimated: bool = False) -> Iterator[None]:
        """Écriture de ``target`` (``size`` octets), réservée tant qu'elle dure. Taille connue supérieure à la place
        libre : :class:`EncodeError` avant l'écriture ; taille estimée : avertissement."""
        target = Path(target)
        needed = max(0, int(size))
        volume = volume_key(target.parent)
        self._admit(target, needed, volume, estimated=estimated)
        try:
            yield
        finally:
            with self._lock:
                self._pending.pop(target, None)

    def _others(self, volume: object, *, estimated: bool) -> int:
        """Octets restant à écrire par les autres écritures en cours sur ce volume."""
        total = 0
        for path, pending in self._pending.items():
            if pending.volume != volume or (pending.estimated and not estimated):
                continue
            try:
                written = path.stat().st_size
            except OSError:
                written = 0
            total += max(0, pending.size - written)
        return total

    def _admit(self, target: Path, needed: int, volume: object, *, estimated: bool) -> None:
        tolerance = 0 if estimated else max(int(needed * _KNOWN_SIZE_TOLERANCE), _KNOWN_SIZE_TOLERANCE_BYTES)
        deadline = time.monotonic() + RELEASE_WAIT_S
        while True:
            if self._cancelled():
                raise TaskCancelledError()
            with self._lock:
                free = free_bytes(target.parent) - self._others(volume, estimated=estimated)
                if free + min(tolerance, max(0, free)) >= needed or estimated:
                    # Écritures estimées en cours : elles n'arrêtent rien, mais comptent dans l'avertissement.
                    free = free_bytes(target.parent) - self._others(volume, estimated=True)
                    self._pending[target] = _Pending(volume, needed, estimated)
                    break
            if time.monotonic() >= deadline:
                raise EncodeError(translate_text(
                    "Espace disque insuffisant dans {directory} : {needed} à écrire pour {name}, {free} disponibles. "
                    "Libérer de l'espace ou choisir un autre dossier.",
                    directory=target.parent, needed=format_bytes(needed), name=target.name,
                    free=format_bytes(max(0, free))))
            time.sleep(0.5)
        if free + min(tolerance, max(0, free)) < needed:
            self._warn(translate_text(
                "Place peut-être insuffisante dans {directory} : environ {needed} à écrire pour {name}, {free} "
                "disponibles.", directory=target.parent, needed=format_bytes(needed), name=target.name,
                free=format_bytes(max(0, free))))


def produced_bytes(artifacts: Iterable[Path | str | None]) -> int:
    """Octets déjà produits qui entrent dans la sortie : borne basse de sa taille."""
    total = 0
    for path in artifacts:
        try:
            total += Path(path).stat().st_size if path is not None else 0
        except OSError:
            continue
    return total


def disk_full_error(exc: BaseException, *directories: Path | None) -> Exception | None:
    """Erreur claire si ``exc`` vient d'un disque plein (message d'outil ou ``OSError``), sinon ``None``."""
    # Sortie de l'outil seule : la commande contient des noms de fichiers.
    if not _DISK_FULL.search(str(getattr(exc, "stderr", None) or exc)):
        return None
    seen: dict[object, tuple[Path, int]] = {}
    for directory in directories:
        if directory is None:
            continue
        try:
            seen.setdefault(volume_key(directory), (Path(directory), free_bytes(directory)))
        except OSError:
            continue
    places = " ; ".join(f"{directory} : {format_bytes(free)}" for directory, free in seen.values())
    error = EncodeError(translate_text(
        "Disque plein pendant l'encodage. Place libre : {places}. Libérer de l'espace ou choisir un autre dossier, "
        "puis relancer.", places=places or "?"))
    error.__cause__ = exc  # commande et sortie de l'outil
    return error


__all__ = [
    "StorageForecast", "TrackStorage", "WriteSpace", "disk_full_error", "format_bytes",
    "free_bytes", "produced_bytes", "storage_forecast", "storage_phases", "volume_key",
]
