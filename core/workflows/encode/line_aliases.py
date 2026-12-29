"""Lignes de sortie qui lisent le même flux d'un même fichier (occurrences, clones, copies ``BACKUP`` d'une
playlist lue dans son artefact P7).

Le planificateur d'encodage indexe délais, calibrations et modes de synchro par (type, chemin, index) : deux lignes
du même flux y partageraient leurs réglages, et la liste des sous-titres les fusionnerait. Au lancement, chaque
ligne en double reçoit son propre chemin — lien physique du fichier dans le dossier de travail, sinon lien
symbolique — et ses réglages (repérés par l'identifiant de ligne) le suivent. Le flux lu reste le même.
"""
from __future__ import annotations

import dataclasses
import os
from collections.abc import Callable
from pathlib import Path

from core.workflows.encode.models import EncodeConfig, EncodeError


def _lines(config: EncodeConfig) -> list[tuple[str, int, Path, int, str | None]]:
    """(type, rang, chemin, index, identifiant) de chaque ligne de sortie, dans l'ordre."""
    found: list[tuple[str, int, Path, int, str | None]] = []
    videos = list(config.video_tracks) or ([config.video] if config.video is not None else [])
    for rank, video in enumerate(videos):
        found.append(("video", rank, Path(video.source_path or config.source), int(video.stream_index or 0),
                      video.track_entry_id))
    for rank, audio in enumerate(config.audio_tracks):
        found.append(("audio", rank, Path(audio.source_path or config.source), int(audio.stream_index),
                      audio.track_entry_id))
    for rank, (path, index) in enumerate(config.subtitle_tracks):
        entry = config.subtitle_entry_ids[rank] if rank < len(config.subtitle_entry_ids) else None
        found.append(("subtitle", rank, Path(path), int(index), entry))
    return found


def duplicate_lines(config: EncodeConfig) -> bool:
    """Au moins deux lignes lisent le même flux du même fichier."""
    keys = [(path, index) for _type, _rank, path, index, _entry in _lines(config)]
    return len(keys) != len(set(keys))


def split_duplicate_lines(config: EncodeConfig, alias: Callable[[Path, int], Path | None]) -> EncodeConfig:
    """Chaque ligne en double (au-delà de la première du flux) lit ``alias(chemin, n)`` ; sa place dans la liste des
    sous-titres la suit. Délais : celui qui désigne la ligne (identifiant) prime ; un délai sans ligne désignée vaut
    pour les lignes du flux qui n'en ont pas de propre."""
    seen: dict[tuple[Path, int], int] = {}
    first: dict[tuple[str, Path, int], str | None] = {}
    moved: dict[tuple[str, int], Path] = {}
    for kind, rank, path, index, entry in _lines(config):
        count = seen.get((path, index), 0)
        seen[(path, index)] = count + 1
        first.setdefault((kind, path, index), entry)
        if count:
            target = alias(path, count)
            if target is not None:  # alias impossible : lignes fusionnées comme avant (avertissement émis)
                moved[(kind, rank)] = target
            elif kind == "subtitle":
                # Fusion impossible : une seule des deux occurrences serait convertie (OCR) ou retouchée.
                other = first[(kind, path, index)] or ""
                if config.subtitle_conversions.get(entry or "") != config.subtitle_conversions.get(other):
                    raise EncodeError(f"Deux lignes lisent la même piste image #{index} de {path.name} avec des "
                                      "conversions OCR différentes, et elles ne peuvent pas être séparées.")
                if config.subtitle_edits.get(entry or "") != config.subtitle_edits.get(other):
                    raise EncodeError(f"Deux lignes lisent le même sous-titre #{index} de {path.name} avec des "
                                      "retouches différentes, et elles ne peuvent pas être séparées.")
    # Sans doublon aussi : un délai propre à la ligne prime sur un délai générique du même flux.
    by_entry = {entry: (kind, rank) for kind, rank, _path, _index, entry in _lines(config) if entry}
    keys = {(kind, rank): (path, index) for kind, rank, path, index, _entry in _lines(config)}

    videos = list(config.video_tracks) or ([config.video] if config.video is not None else [])
    videos = [dataclasses.replace(video, source_path=moved[("video", rank)]) if ("video", rank) in moved else video
              for rank, video in enumerate(videos)]
    audio = [dataclasses.replace(track, source_path=moved[("audio", rank)]) if ("audio", rank) in moved else track
             for rank, track in enumerate(config.audio_tracks)]
    subtitles = [(moved.get(("subtitle", rank), Path(path)), index)
                 for rank, (path, index) in enumerate(config.subtitle_tracks)]
    def designated(offset) -> tuple[str, int] | None:
        line = by_entry.get(offset.track_entry_id or "")
        kind = offset.track_type.strip().lower()
        if line is not None and line[0] == kind and keys.get(line) == (Path(offset.source_path),
                                                                       int(offset.stream_index)):
            return line
        return None

    owned = {line for offset in config.track_time_offsets if (line := designated(offset)) is not None}
    offsets = []
    for offset in config.track_time_offsets:
        line = designated(offset)
        if line is not None:
            target = moved.get(line)
            offsets.append(offset if target is None else dataclasses.replace(offset, source_path=target))
            continue
        # Délai sans ligne désignée : lignes du flux sans délai propre (première comprise, sur le chemin d'origine).
        kind = offset.track_type.strip().lower()
        stream = (Path(offset.source_path), int(offset.stream_index))
        lines = [line for line, key in keys.items() if line[0] == kind and key == stream]
        same = [line for line in lines if line not in owned]
        if not lines or any(line not in moved for line in same):
            offsets.append(offset)  # flux sans ligne (repli du planificateur) ou première ligne sans délai propre
        offsets += [dataclasses.replace(offset, source_path=moved[line]) for line in same if line in moved]
    origins = dict(config.line_origins)
    origins.update({str(target): str(keys[line][0]) for line, target in moved.items()})
    return dataclasses.replace(
        config,
        video=videos[0] if videos else config.video,
        video_tracks=videos if config.video_tracks else [],
        audio_tracks=audio, subtitle_tracks=subtitles, track_time_offsets=offsets, line_origins=origins,
    )


def planned_alias(path: Path, count: int) -> Path:
    """Alias d'un aperçu, sans rien créer : le même fichier (racine du disque d'une playlist), par un détour
    ``dossier/..`` propre à chaque occurrence."""
    from core.bluray import find_disc_root, is_bluray_playlist

    root = find_disc_root(path) if is_bluray_playlist(path) else None
    base = Path(root or Path(path).parent).resolve()
    return base.joinpath(*("..", base.name) * count, Path(path).relative_to(root or Path(path).parent))


def work_dir_alias(work_dir: Path, warn: Callable[[str], None] | None = None) -> Callable[[Path, int], Path | None]:
    """Alias d'un fichier dans le dossier de travail : lien physique (même volume), sinon lien symbolique ; playlist
    Blu-ray : lien symbolique vers la racine du disque (``bluray:`` lit le disque d'après le chemin)."""
    def alias(path: Path, count: int) -> Path | None:
        try:
            return _alias(path, count)
        except EncodeError as exc:
            # Volume différent sans lien symbolique (Windows sans droit) : le job continue, lignes fusionnées.
            if warn is not None:
                warn(f"{exc} Les lignes de cette piste partagent son réglage.")
            return None

    def _alias(path: Path, count: int) -> Path:
        import hashlib

        from core.bluray import find_disc_root, is_bluray_playlist
        from core.subtitles.sources import source_files

        root = find_disc_root(path) if is_bluray_playlist(path) else None
        if root is not None:
            digest = hashlib.sha256(str(Path(root).resolve()).encode("utf-8")).hexdigest()[:16]
            linked = work_dir / "lignes" / digest / str(count) / Path(root).name
            if not linked.is_symlink():
                linked.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.symlink(Path(root).resolve(), linked, target_is_directory=True)
                except OSError as exc:
                    raise EncodeError(f"Deux lignes lisent la même piste de {path.name} : alias impossible dans le "
                                      f"dossier de travail ({exc}).") from exc
            elif not os.path.samefile(linked, root):
                raise EncodeError(f"Alias de ligne {linked} occupé par un autre disque que {Path(root).name}.")
            return linked / Path(path).relative_to(root)

        # Un dossier par fichier source et par occurrence : deux sources de même nom n'ont jamais le même alias.
        digest = hashlib.sha256(str(Path(path).resolve()).encode("utf-8")).hexdigest()[:16]
        folder = work_dir / "lignes" / digest / str(count)
        folder.mkdir(parents=True, exist_ok=True)
        for item in source_files(path):  # un .idx n'est lu qu'avec son .sub
            _link(item, folder / item.name)
        return folder / path.name

    def _link(path: Path, target: Path) -> None:
        if target.exists() or target.is_symlink():
            if not target.exists() or not os.path.samefile(target, path):
                raise EncodeError(f"Alias de ligne {target} occupé par un autre fichier que {path.name}.")
            return
        try:
            os.link(path, target)
        except OSError:
            try:
                os.symlink(path.resolve(strict=True), target)
            except OSError as exc:
                raise EncodeError(f"Deux lignes lisent la même piste de {path.name} : alias impossible dans le dossier "
                                  f"de travail ({exc}).") from exc
    return alias


__all__ = ["duplicate_lines", "planned_alias", "split_duplicate_lines", "work_dir_alias"]
