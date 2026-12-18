"""Cache et chronométrage de la préparation des plans (Hybrid Studio, saison).

Les résultats sont liés à l'identité du fichier (chemin, inode, taille, dates
de modification et de changement) : un fichier modifié ou remplacé n'est
jamais servi depuis le cache. Le
cache appartient à une session (un panneau) et peut être partagé entre les
threads de préparation.
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Generator, Iterable

from core.media_info_fetcher import TmdbResponseCache
from core.session_cache import SessionCache

if TYPE_CHECKING:
    from core.inspector import FileInfo, FileInspector

#: Clé, puis inode, taille et dates (playlist : de la MPLS ouverte par libbluray, puis de la MPLS demandée).
FileIdentity = tuple[str | int, ...]


def identity_key(path: Path) -> str:
    """Clé de chemin d'une identité : chemin résolu ; playlist Blu-ray : racine de son disque et numéro du titre en
    plus (le titre est ouvert depuis la racine, jamais depuis le MPLS, qui peut être un lien)."""
    from core.bluray import find_disc_root, is_bluray_playlist, playlist_id_from_path

    key = str(Path(path).resolve())
    if is_bluray_playlist(path):
        root = find_disc_root(path)
        key = f"{Path(root).resolve() if root is not None else ''}|{playlist_id_from_path(Path(path))}|{key}"
    return key


def _opened_playlist(path: Path) -> Path:
    from core.bluray import effective_playlist, is_bluray_playlist

    if not is_bluray_playlist(path):
        return path
    try:
        return effective_playlist(path)
    except ValueError:
        return path


def file_identity(path: Path) -> FileIdentity | None:
    """Chemin résolu, inode, taille et dates ; None si le fichier est illisible.

    L'inode et la date de changement (ctime) distinguent un fichier remplacé
    ou réécrit à taille égale avec une date de modification préservée.
    """
    try:
        # Playlist : état de la MPLS que libbluray ouvre réellement (principale valide, sinon sa copie BACKUP), lue
        # par les sondes et l'inspection, et de la MPLS demandée (lue par l'inspection si aucune n'est valide).
        opened = _opened_playlist(path)
        stats = [opened.stat()] + ([Path(path).stat()] if opened != Path(path) else [])
        return (identity_key(path), *(value for stat in stats for value in (
            stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)))
    except OSError:
        return None


@dataclass(frozen=True)
class SubtitleTextSummary:
    """Ce que la détection forcés / SDH retient du texte d'une piste."""

    count: int
    #: Première description sonore trouvée (``[musique]``…), vide sinon.
    sound_description: str


class PreparationCache:
    """Inspections, résumés de sous-titres et réponses TMDB d'une session."""

    def __init__(self, *, max_entries: int = 1024) -> None:
        self._results: SessionCache[tuple[Any, ...], Any] = SessionCache(max_entries)
        #: Réponses JSON TMDB par URL, partagées par les préparations parallèles.
        self.tmdb_responses = TmdbResponseCache()

    def _get(self, key: tuple[Any, ...]) -> Any | None:
        return self._results.get(key)

    def _put(self, key: tuple[Any, ...], value: Any) -> None:
        self._results.put(key, value)

    def retain(self, paths: Iterable[Path]) -> None:
        """Garde seulement les entrées des fichiers `paths` (nouvelle matrice : celles des autres
        saisons ne servent plus, la mémoire des inspections est rendue)."""
        kept: set[str] = set()
        for path in paths:
            try:
                kept.add(identity_key(Path(path)))  # même clé que les identités mémorisées (playlists comprises)
            except (OSError, TypeError, ValueError):
                continue
        self._results.retain(lambda key: bool(key[1] and key[1][0] in kept))

    def inspect(self, inspector: FileInspector, path: Path) -> FileInfo:
        """``inspector.inspect(path)`` mémorisé ; chaque appel reçoit sa propre copie."""
        identity = file_identity(path)
        key = ("inspection", identity, inspector.tool_signature)
        if identity is None:
            return inspector.inspect(path)
        return self._results.get_or_load(key, lambda: inspector.inspect(path),
                                         cache_if=lambda _info: file_identity(path) == identity)

    def cached_inspection(self, inspector: FileInspector, path: Path) -> FileInfo | None:
        """Inspection déjà mémorisée de ``path`` (copie), sans en lancer une nouvelle."""
        identity = file_identity(path)
        return None if identity is None else self._get(("inspection", identity, inspector.tool_signature))

    def subtitle_summary(self, identity: FileIdentity, stream_index: int) -> SubtitleTextSummary | None:
        return self._get(("subtitle", identity, stream_index))

    def store_subtitle_summary(self, identity: FileIdentity, stream_index: int, summary: SubtitleTextSummary) -> None:
        self._put(("subtitle", identity, stream_index), summary)

    def subtitle_cues(self, identity: FileIdentity, key: tuple[Any, ...]) -> Any | None:
        """Répliques d'une piste texte (:func:`core.subtitles.cues.read_subtitle_cues`, objet immuable)."""
        return self._get(("subtitle-cues", identity, key))

    def store_subtitle_cues(self, identity: FileIdentity, key: tuple[Any, ...], track: Any) -> None:
        self._put(("subtitle-cues", identity, key), track)


@dataclass
class StepTimings:
    """Durées cumulées par étape d'un plan (un thread)."""

    values: dict[str, float] = field(default_factory=dict)

    @contextmanager
    def measure(self, step: str) -> Generator[None, None, None]:
        start = time.perf_counter()
        try:
            yield
        finally:
            self.values[step] = self.values.get(step, 0.0) + time.perf_counter() - start

    def summary(self) -> str:
        return " · ".join(f"{step} {seconds:.1f} s" for step, seconds in self.values.items())


@dataclass
class PreparationContext:
    """Cache, chronométrage et annulation transmis aux constructeurs de plan."""

    cache: PreparationCache | None = None
    timings: StepTimings = field(default_factory=StepTimings)
    cancel_event: threading.Event | None = None

    def cancel_kwargs(self) -> dict[str, threading.Event]:
        """``cancel_event`` à transmettre s'il existe (analyseurs remplaçables sans ce paramètre)."""
        return {"cancel_event": self.cancel_event} if self.cancel_event is not None else {}

    @contextmanager
    def measure(self, step: str) -> Generator[None, None, None]:
        with self.timings.measure(step):
            yield
