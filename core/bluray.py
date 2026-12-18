"""Blu-ray BDMV/MPLS helpers.

Muxiveo keeps the selected ``.mpls`` path as the logical source path.  When an
external FFmpeg-family tool needs to read it, these helpers translate that path
to the libbluray protocol form: ``-playlist N -i bluray:/disc/root``.
"""

from __future__ import annotations

import functools
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path


_MPLS_RE = re.compile(r"^(\d{5})\.mpls$", re.IGNORECASE)
_MPLS_TIMEBASE = 45_000.0


@dataclass(frozen=True)
class BluRaySegment:
    clip_id: str
    path: Path
    in_time_s: float
    out_time_s: float
    duration_s: float


@dataclass(frozen=True)
class BluRayStreamInfo:
    kind: str
    ordinal: int
    pid: int
    coding_type: int
    language: str = ""


@dataclass(frozen=True)
class BluRayTitle:
    playlist_id: int
    playlist_path: Path
    disc_root: Path
    duration_s: float
    segments: tuple[BluRaySegment, ...] = field(default_factory=tuple)
    streams: tuple[BluRayStreamInfo, ...] = field(default_factory=tuple)

    @property
    def size_bytes(self) -> int:
        total = 0
        seen: set[Path] = set()
        for segment in self.segments:
            if segment.path in seen:
                continue
            seen.add(segment.path)
            try:
                total += segment.path.stat().st_size
            except OSError:
                pass
        return total

    @property
    def label(self) -> str:
        return f"{self.playlist_id:05d}.mpls"

    @property
    def stream_by_pid(self) -> dict[int, BluRayStreamInfo]:
        return {stream.pid: stream for stream in self.streams}


def playlist_id_from_path(path: Path) -> int | None:
    match = _MPLS_RE.match(Path(path).name)
    if not match:
        return None
    return int(match.group(1))


def is_bluray_playlist(path: Path | str) -> bool:
    path = Path(path)
    return playlist_id_from_path(path) is not None and path.parent.name.upper() == "PLAYLIST"


def find_disc_root(path: Path | str) -> Path | None:
    path = Path(path)
    candidates: list[Path] = []
    if path.is_file():
        candidates.extend([path.parent.parent.parent, path.parent.parent, path.parent])
    else:
        candidates.extend([path, path.parent])

    for candidate in candidates:
        if not candidate:
            continue
        if (candidate / "BDMV" / "index.bdmv").is_file() or (candidate / "BDMV" / "BACKUP" / "index.bdmv").is_file():
            return candidate
        if candidate.name.upper() == "BDMV" and (
            (candidate / "index.bdmv").is_file()
            or (candidate / "BACKUP" / "index.bdmv").is_file()
        ):
            return candidate.parent
    return None


def playlist_path_for(path: Path | str, playlist_id: int | None = None) -> Path | None:
    path = Path(path)
    if is_bluray_playlist(path):
        return path
    disc_root = find_disc_root(path)
    if disc_root is None or playlist_id is None:
        return None
    candidate = disc_root / "BDMV" / "PLAYLIST" / f"{int(playlist_id):05d}.mpls"
    return candidate if candidate.is_file() else None


def _decode_ascii(value: bytes) -> str:
    return value.decode("ascii", errors="ignore")


def _stn_language(value: bytes) -> str:
    """Code ISO 639-2 d'une entrée STN ; octets nuls ou autre chose que trois lettres : aucune langue."""
    language = _decode_ascii(value)
    return language if len(language) == 3 and language.isalpha() else ""


def _parse_stream_pid(entry: bytes) -> int | None:
    if len(entry) < 4 or entry[1] != 0x01:
        return None
    return int.from_bytes(entry[2:4], "big")


def _parse_mpls_stn_table(item: bytes) -> tuple[BluRayStreamInfo, ...]:
    stn_start = 34
    if stn_start + 16 > len(item):
        return ()
    stn_length = int.from_bytes(item[stn_start:stn_start + 2], "big")
    if stn_length <= 0 or stn_start + 2 + stn_length > len(item):
        return ()

    counts = item[stn_start + 4:stn_start + 11]
    if len(counts) < 7:
        return ()
    stream_kinds = (
        "video",
        "audio",
        "subtitle",
        "interactive_graphics",
        "secondary_audio",
        "secondary_video",
        "pip_subtitle",
    )
    pos = stn_start + 16
    streams: list[BluRayStreamInfo] = []
    for kind, count in zip(stream_kinds, counts):
        for ordinal in range(int(count)):
            if pos >= len(item):
                return tuple(streams)
            entry_len = int(item[pos])
            entry = item[pos:pos + 1 + entry_len]
            pos += 1 + entry_len
            if pos >= len(item):
                return tuple(streams)
            attr_len = int(item[pos])
            attr = item[pos:pos + 1 + attr_len]
            pos += 1 + attr_len

            pid = _parse_stream_pid(entry)
            if pid is None or len(attr) < 2:
                continue
            coding_type = int(attr[1])
            language = ""
            if kind in {"audio", "secondary_audio"} and len(attr) >= 6:
                language = _stn_language(attr[3:6])
            elif kind in {"subtitle", "interactive_graphics", "pip_subtitle"} and len(attr) >= 5:
                language = _stn_language(attr[2:5])
            streams.append(
                BluRayStreamInfo(
                    kind=kind,
                    ordinal=ordinal,
                    pid=pid,
                    coding_type=coding_type,
                    language=language,
                )
            )
    return tuple(streams)


def _parse_mpls_playitems(
    playlist_path: Path,
    disc_root: Path,
) -> tuple[tuple[BluRaySegment, ...], tuple[BluRayStreamInfo, ...]]:
    data = playlist_path.read_bytes()
    if len(data) < 20 or data[:4] != b"MPLS":
        return (), ()
    playlist_start = int.from_bytes(data[8:12], "big")
    if playlist_start <= 0 or playlist_start + 10 > len(data):
        return (), ()
    item_count = int.from_bytes(data[playlist_start + 6:playlist_start + 8], "big")
    pos = playlist_start + 10
    segments: list[BluRaySegment] = []
    streams: tuple[BluRayStreamInfo, ...] = ()
    stream_dir = disc_root / "BDMV" / "STREAM"
    for _ in range(item_count):
        if pos + 2 > len(data):
            break
        item_len = int.from_bytes(data[pos:pos + 2], "big")
        item = data[pos:pos + 2 + item_len]
        pos += 2 + item_len
        if len(item) < 22:
            continue
        clip_id = _decode_ascii(item[2:7])
        codec_id = _decode_ascii(item[7:11])
        if not re.fullmatch(r"\d{5}", clip_id) or codec_id != "M2TS":
            continue
        if not streams:
            streams = _parse_mpls_stn_table(item)
        in_ticks = int.from_bytes(item[14:18], "big")
        out_ticks = int.from_bytes(item[18:22], "big")
        duration_ticks = max(0, out_ticks - in_ticks)
        segments.append(
            BluRaySegment(
                clip_id=clip_id,
                path=stream_dir / f"{clip_id}.m2ts",
                in_time_s=in_ticks / _MPLS_TIMEBASE,
                out_time_s=out_ticks / _MPLS_TIMEBASE,
                duration_s=duration_ticks / _MPLS_TIMEBASE,
            )
        )
    return tuple(segments), streams


def title_for_playlist(path: Path | str) -> BluRayTitle | None:
    playlist_path = Path(path)
    playlist_id = playlist_id_from_path(playlist_path)
    disc_root = find_disc_root(playlist_path)
    if playlist_id is None or disc_root is None or not playlist_path.is_file():
        return None
    try:
        segments, streams = _parse_mpls_playitems(playlist_path, disc_root)
    except OSError:  # illisible (droits, erreur d'E/S) : comme une MPLS invalide, libbluray passe à la copie
        segments, streams = (), ()
    return BluRayTitle(
        playlist_id=playlist_id,
        playlist_path=playlist_path,
        disc_root=disc_root,
        duration_s=sum(segment.duration_s for segment in segments),
        segments=segments,
        streams=streams,
    )


def playlist_stream_language(path: Path | str, stream: Mapping[str, object]) -> str:
    """Langue d'un flux FFprobe d'une playlist d'après la table STN de la MPLS que libbluray ouvre
    (:func:`effective_playlist`, par PID : FFprobe n'en donne aucune) ; ``""`` hors playlist ou flux absent."""
    if not is_bluray_playlist(path):
        return ""
    try:
        pid = int(str(stream.get("id")), 0)
        opened = effective_playlist(path)
        state = opened.stat()
    except (TypeError, ValueError, OSError):
        return ""
    identity = (state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns, state.st_ctime_ns)
    try:  # racine ou lecture en échec : rien de mémorisé, relue au prochain appel
        disc_root = find_disc_root(opened)
        if disc_root is None:
            return ""
        return dict(_stn_languages(str(opened), str(disc_root), identity)).get(pid, "")
    except OSError:
        return ""


def opened_title(path: Path | str) -> BluRayTitle | None:
    """Titre de la MPLS que libbluray ouvre (:func:`effective_playlist`) ; aucune valide : la MPLS demandée."""
    try:
        path = effective_playlist(path)
    except ValueError:
        pass
    return title_for_playlist(path)


@functools.lru_cache(maxsize=32)
def _stn_languages(path: str, disc_root: str, _identity: tuple[int, ...]) -> tuple[tuple[int, str], ...]:
    """PID → langue de la table STN d'une MPLS, lue une fois par identité du fichier (inode, taille, dates) ;
    ``OSError`` propagée (jamais mémorisée)."""
    _segments, streams = _parse_mpls_playitems(Path(path), Path(disc_root))
    return tuple((stream.pid, stream.language) for stream in streams)


def discover_titles(path: Path | str, *, min_duration_s: float = 0.0) -> list[BluRayTitle]:
    disc_root = find_disc_root(path)
    if disc_root is None:
        return []
    playlist_dir = disc_root / "BDMV" / "PLAYLIST"
    titles: list[BluRayTitle] = []
    for playlist_path in sorted(playlist_dir.glob("*.mpls")):
        title = title_for_playlist(playlist_path)
        if title is None or title.duration_s <= 0 or title.duration_s < min_duration_s:
            continue
        titles.append(title)
    return sorted(
        titles,
        key=lambda title: (-title.duration_s, -title.size_bytes, title.playlist_id),
    )


def ffmpeg_input_args(path: Path | str) -> list[str]:
    path = Path(path)
    title = title_for_playlist(path) if is_bluray_playlist(path) else None
    if title is None:
        return ["-i", str(path)]
    return ["-playlist", str(title.playlist_id), "-i", f"bluray:{title.disc_root}"]


def append_ffmpeg_input_args(cmd: list[str], path: Path | str, cli_path=lambda value: str(value)) -> None:
    title = title_for_playlist(path) if is_bluray_playlist(path) else None
    if title is None:
        cmd.extend(["-i", cli_path(path)])
        return
    cmd.extend(["-playlist", str(title.playlist_id), "-i", f"bluray:{cli_path(title.disc_root)}"])


def ffprobe_input_args(path: Path | str) -> list[str]:
    path = Path(path)
    title = title_for_playlist(path) if is_bluray_playlist(path) else None
    if title is None:
        return [str(path)]
    return ["-playlist", str(title.playlist_id), "-i", f"bluray:{title.disc_root}"]


#: Analyse refusée sur une playlist de plusieurs segments (horodatages discontinus : recherche et origine incertaines).
UNSUPPORTED_ANALYSIS_PLAYLIST = ("Playlist Blu-ray de plusieurs segments : analyse non prise en charge ; remuxer "
                                 "d'abord la playlist.")


#: Protocole ``bluray:`` de FFmpeg : au moins un titre de 180 s sur le disque, même avec ``-playlist N``.
SHORT_TITLES_DISC = ("Disque Blu-ray sans aucun titre d'au moins 3 minutes : FFmpeg ne l'ouvre pas (« 0 usable "
                     "playlists ») ; remuxer d'abord la playlist.")
_OPENS: dict[tuple, str | None] = {}


def _playlist_files_state(disc_root: Path) -> tuple:
    """État (nom, taille, date) des MPLS principales et de sauvegarde : une réécriture sur place l'invalide."""
    state = []
    for folder in (disc_root / "BDMV" / "PLAYLIST", disc_root / "BDMV" / "BACKUP" / "PLAYLIST"):
        try:
            entries = sorted(folder.iterdir())
        except OSError:
            continue
        for entry in entries:
            try:
                info = entry.stat()
            except OSError:
                continue
            state.append((str(entry), info.st_size, info.st_mtime_ns))
    return tuple(state)


def require_bluray_opens(ffprobe: str, path: Path | str, *, cancel_event=None) -> None:
    """La playlist s'ouvre par ``bluray:`` avec le FFprobe configuré (libbluray tranche, pas un parseur réécrit) :
    sinon ``ValueError`` — disque sans titre de 180 s (``SHORT_TITLES_DISC``) ou motif de FFprobe. Fichier ordinaire :
    rien. Verdict mémorisé par (FFprobe, playlist, état des MPLS du disque)."""
    from core.subprocess_utils import ProbeCancelledError, run_probe

    path = Path(path)
    if not is_bluray_playlist(path):
        return
    root = find_disc_root(path)
    playlist_id = playlist_id_from_path(path)
    if root is None or playlist_id is None:
        raise ValueError(f"Playlist Blu-ray invalide : {path}")
    key = (str(ffprobe), str(root), playlist_id, _playlist_files_state(root))
    if key not in _OPENS:
        command = [str(ffprobe), "-v", "info", "-playlist", str(playlist_id), "-i", f"bluray:{root}",
                   "-show_entries", "format=nb_streams", "-of", "json"]
        try:
            result = run_probe(command, timeout=120, cancel_event=cancel_event)
        except ProbeCancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — sonde impossible : motif transmis
            raise ValueError(f"FFprobe n'ouvre pas la playlist Blu-ray : {exc}") from exc
        stderr = result.stderr or ""
        if result.returncode == 0:
            _OPENS[key] = None
        elif "0 usable playlists" in stderr:
            _OPENS[key] = SHORT_TITLES_DISC
        else:
            # Échec d'une autre nature (clip absent, droits…) : jamais mémorisé, retenté au prochain appel.
            last = next((line for line in reversed(stderr.splitlines()) if line.strip()), "")
            raise ValueError(f"FFprobe n'ouvre pas la playlist Blu-ray : {last}")
    reason = _OPENS[key]
    if reason is not None:
        raise ValueError(reason)


def analysis_title(path: Path | str) -> BluRayTitle | None:
    """Titre d'une playlist analysable (synchro, forme d'onde, écoute) : un seul PlayItem, lu par ``bluray:``.

    Fichier ordinaire : ``None``. Playlist illisible ou de plusieurs segments : ``ValueError`` (motif du refus).
    Un seul PlayItem : horodatages continus, recherche ``-ss`` exacte (mesurée sur un disque UHD réel :
    échantillons identiques à ceux du clip lu directement, à 7, 1500, 3000 et 3900 s).

    Coût de la recherche : libbluray ramène une position au point d'entrée qui la précède, FFmpeg garde celle qu'il a
    demandée (``avio_seek``). Exacte en temps, elle cherche d'abord la fin du titre en avançant de quelques octets
    à la fois, une image décodée par pas : rapide si le titre s'achève sur des images légères (générique), plusieurs
    minutes sinon (titre coupé en plein film, FFmpeg 8.1 et 9.0, libbluray 1.4).
    """
    path = Path(path)
    if not is_bluray_playlist(path):
        return None
    path = effective_playlist(path)
    title = title_for_playlist(path)
    if title is None or not title.segments:
        raise ValueError(f"Playlist Blu-ray invalide : {path}")
    if len(title.segments) != 1 or _declared_play_items(path) != 1:
        raise ValueError(UNSUPPORTED_ANALYSIS_PLAYLIST)
    segment = title.segments[0]
    if not segment.out_time_s > segment.in_time_s:
        raise ValueError(f"Playlist Blu-ray invalide : {path}")
    return title


def effective_playlist(path: Path | str) -> Path:
    """MPLS que libbluray ouvre pour ce numéro : ``NNNNN.mpls`` de ``BDMV/PLAYLIST`` si elle franchit ses contrôles
    de structure, sinon sa copie ``BDMV/BACKUP/PLAYLIST`` ; ni l'une ni l'autre : ``ValueError``. Une requête qui
    désigne la copie, ou une principale que libbluray rejetterait, est ainsi validée sur la playlist réellement lue."""
    path = Path(path)
    root = find_disc_root(path)
    playlist_id = playlist_id_from_path(path)
    if root is None or playlist_id is None:
        return path
    name = f"{playlist_id:05d}.mpls"  # nom que libbluray construit
    for candidate in (root / "BDMV" / "PLAYLIST" / name, root / "BDMV" / "BACKUP" / "PLAYLIST" / name):
        if candidate.is_file() and _mpls_parses_like_libbluray(candidate):
            return candidate
    raise ValueError(f"Playlist Blu-ray illisible : {path}")


def _u32(data: bytes, offset: int) -> int:
    if offset < 0 or offset + 4 > len(data):
        raise ValueError("lecture hors du fichier")
    return int.from_bytes(data[offset:offset + 4], "big")


def _mpls_parses_like_libbluray(path: Path) -> bool:
    """La MPLS franchit les contrôles de structure de libbluray (``mpls_parse.c``, versions 0100, 0200, 0240, 0300) :
    en-tête, sections PlayList et PlayListMark entières dans le fichier, chaque PlayItem, SubPath et SubPlayItem dans
    sa section, marques comprises dans la leur. Un échec fait passer libbluray à la copie ``BACKUP`` : la validation
    doit suivre le même choix. Contrôle de structure minimal, volontairement non étendu (réécrire le parseur de
    libbluray l'imiterait sans l'égaler) : une principale malformée plus finement, divergente de sa ``BACKUP``,
    reste une limite connue, à lever par une interrogation directe de libbluray si une liaison est livrée."""
    try:
        data = path.read_bytes()
        if len(data) < 40 or data[:4] != b"MPLS" or data[4:8] not in (b"0100", b"0200", b"0240", b"0300"):
            return False
        playlist, marks = _u32(data, 8), _u32(data, 12)
        playlist_end = playlist + 4 + _u32(data, playlist)
        marks_end = marks + 4 + _u32(data, marks)
        if not (40 <= playlist and playlist_end <= len(data) and 40 <= marks and marks_end <= len(data)):
            return False
        count = int.from_bytes(data[playlist + 6:playlist + 8], "big")
        position = playlist + 10
        for _ in range(count):
            position += 2 + int.from_bytes(data[position:position + 2], "big")
            if position > playlist_end:
                return False
        if count == 0:
            return False
        # SubPaths : chacun entier dans la section, ses SubPlayItems entiers dans le SubPath.
        for _ in range(int.from_bytes(data[playlist + 8:playlist + 10], "big")):
            sub_end = position + 4 + _u32(data, position)
            if sub_end > playlist_end or position + 10 > sub_end:
                return False
            item = position + 10
            for _ in range(data[position + 9]):
                item += 2 + int.from_bytes(data[item:item + 2], "big")
                if item > sub_end:
                    return False
            position = sub_end
        mark_count = int.from_bytes(data[marks + 4:marks + 6], "big")
        return marks + 6 + 14 * mark_count <= marks_end
    except (OSError, ValueError, IndexError):  # illisible (droits…) : libbluray passe aussi à la copie
        return False


def disc_tree_of(path: Path | str) -> list[Path]:
    """Emplacements du disque d'une playlist, jamais destinations d'une écriture : ``BDMV`` (toutes les MPLS, CLPI,
    clips et sauvegardes que libbluray inventorie ou ouvre), ``CERTIFICATE``, la cible de tout dossier lié qu'ils
    contiennent — liens imbriqués suivis, cycles écartés — et la cible de tout fichier lié. ``[]`` pour un fichier
    ordinaire."""
    path = Path(path)
    root = find_disc_root(path) if is_bluray_playlist(path) else None
    if root is None:
        return []
    places: list[Path] = [root / "BDMV", root / "CERTIFICATE"]
    pending = list(places)
    visited: set[Path] = set()
    while pending:
        folder = pending.pop()
        try:
            real = folder.resolve()
        except (OSError, RuntimeError):  # racine en boucle : son chemin lexical reste protégé
            continue
        if real in visited:
            continue
        visited.add(real)
        for current, directories, files in os.walk(folder):
            for name in directories:
                entry = Path(current) / name
                try:
                    if entry.is_symlink():
                        target = entry.resolve()
                        places.append(target)
                        pending.append(target)
                except (OSError, RuntimeError):  # lien en boucle ou illisible : sans cible à protéger
                    continue
            for name in files:
                entry = Path(current) / name
                try:
                    if entry.is_symlink():
                        places.append(entry.resolve())
                except (OSError, RuntimeError):
                    continue
    return list(dict.fromkeys(places))


def _resolved(path: Path) -> Path | None:
    """Chemin résolu, ou ``None`` pour un lien en boucle ou illisible (``RuntimeError`` avant Python 3.13)."""
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return None


def disc_write_conflict(output: Path | str, sources) -> str | None:
    """Motif de refus si ``output`` désigne un emplacement d'un disque Blu-ray lu (``disc_tree_of``) : chemin tel
    qu'écrit, entrée que le remplacement modifiera (parent résolu + dernier composant) et cible résolue ; ``None``
    sinon."""
    output = Path(output)
    # Python < 3.13 : boucle de liens = RuntimeError (OSError ensuite) ; chemin lexical seul dans ce cas.
    places = {Path(os.path.abspath(output))}
    if (parent := _resolved(output.parent)) is not None:
        places.add(parent / output.name)
    if (target := _resolved(output)) is not None:
        places.add(target)
    for source in sources:
        if source is None:
            continue
        for tree in disc_tree_of(source):
            roots = {Path(os.path.abspath(tree)), *((real,) if (real := _resolved(tree)) is not None else ())}
            if any(place == root or place.is_relative_to(root) for place in places for root in roots):
                return f"{output} désigne un fichier du disque Blu-ray ({tree}) ; rien n'a été écrit."
    if any(source is not None and is_bluray_playlist(source) for source in sources):
        # Même disque vu par un autre chemin (montage réseau, autre point de montage) : structure de disque, sur le
        # chemin tel qu'écrit et résolu (alias de répertoire).
        parents: list[Path] = [Path(os.path.normpath(output.parent))]  # « .. » lexicaux résolus
        try:
            parents.append(output.parent.resolve())
        except (OSError, RuntimeError):
            pass
        for parent in parents:
            parts = [part.upper() for part in parent.parts]
            if any(parts[index] == "BDMV" and parts[index + 1] in _DISC_DATA_FOLDERS for index in range(len(parts) - 1)):
                return f"{output} désigne un fichier de structure Blu-ray ; rien n'a été écrit."
        if output.suffix.lower() in _DISC_DATA_SUFFIXES:
            return f"{output} désigne un fichier de structure Blu-ray ; rien n'a été écrit."
        # Répertoire du disque monté sous un autre nom (bind mount, lien physique de répertoire) : même identité.
        folders = _tree_directory_identities([tree for source in sources if source is not None
                                              for tree in disc_tree_of(source)])
        for folder in {ancestor for parent in parents for ancestor in (parent, *parent.parents)}:
            try:
                stat = folder.stat()
            except OSError:
                continue
            if (stat.st_dev, stat.st_ino) in folders:
                return f"{output} désigne un fichier de structure Blu-ray ; rien n'a été écrit."
    for source in sources:
        if source is None:
            continue
        for protected in playlist_disc_files(source):
            reason = _protected_alias(protected, output)
            if reason:
                return reason
    return None


_DISC_DATA_FOLDERS = frozenset({"STREAM", "CLIPINF", "PLAYLIST", "BACKUP"})


def _tree_directory_identities(trees: list[Path]) -> set[tuple[int, int]]:
    """(périphérique, inode) des répertoires de l'arborescence protégée (``BDMV``, ``CERTIFICATE`` et dessous)."""
    found: set[tuple[int, int]] = set()
    for tree in trees:
        try:
            if not tree.is_dir():
                continue
            for folder, _dirs, _files in os.walk(tree, followlinks=False):
                stat = os.stat(folder)
                found.add((stat.st_dev, stat.st_ino))
        except OSError:
            continue
    return found
_DISC_DATA_SUFFIXES = frozenset({".m2ts", ".clpi", ".mpls", ".bdmv"})
_ALIAS_EDGE = 64 * 1024


def _protected_alias(protected: Path, output: Path) -> str | None:
    """Fichier du disque lu par la playlist et destination : même fichier (chemin, lien, lien physique, montage
    lié), ou destination existante de même taille et mêmes extrémités (64 Kio), alias plausible par un montage
    réseau ; comparaison impossible → refus."""
    from core.workflows.common.path_safety import same_filesystem_target

    if not protected.exists():
        return None
    if same_filesystem_target(protected, output):
        return f"{output} est un fichier lu sur le disque Blu-ray ({protected.name}) ; rien n'a été écrit."
    if not output.exists():
        return None
    try:
        if not output.is_file() or output.stat().st_size != protected.stat().st_size:
            return None
        with protected.open("rb") as left, output.open("rb") as right:
            size = protected.stat().st_size
            same = left.read(_ALIAS_EDGE) == right.read(_ALIAS_EDGE)
            if same and size > _ALIAS_EDGE:
                left.seek(max(0, size - _ALIAS_EDGE))
                right.seek(max(0, size - _ALIAS_EDGE))
                same = left.read(_ALIAS_EDGE) == right.read(_ALIAS_EDGE)
    except OSError:
        return (f"{output} : comparaison impossible avec {protected.name} du disque Blu-ray ; choisir un autre nom. "
                "Rien n'a été écrit.")
    if same:
        return (f"{output} peut-être identique à {protected.name} du disque Blu-ray ; choisir un autre nom. "
                "Rien n'a été écrit.")
    return None


def _declared_play_items(path: Path) -> int:
    """Nombre de PlayItems déclaré dans l'en-tête de la MPLS (et non ceux que le parseur a pu lire)."""
    data = path.read_bytes()
    start = int.from_bytes(data[8:12], "big") if len(data) >= 12 else 0
    if data[:4] != b"MPLS" or start <= 0 or start + 8 > len(data):
        return 0
    return int.from_bytes(data[start + 6:start + 8], "big")


def analysis_input_args(path: Path | str) -> list[str]:
    """Entrée FFmpeg d'une analyse : ``-i fichier``, ou la playlist par ``bluray:`` (``analysis_title``)."""
    title = analysis_title(path)
    if title is None:
        return ["-i", str(path)]
    return ["-playlist", str(title.playlist_id), "-i", f"bluray:{title.disc_root}"]


def analysis_probe_args(path: Path | str) -> list[str]:
    """Entrée FFprobe d'une analyse (mêmes règles que ``analysis_input_args``)."""
    title = analysis_title(path)
    if title is None:
        return [str(path)]
    return ["-playlist", str(title.playlist_id), "-i", f"bluray:{title.disc_root}"]


def playlist_disc_files(path: Path | str) -> list[Path]:
    """Fichiers du disque lus pour ouvrir une playlist par ``bluray:``, à protéger comme sources : MPLS, CLPI et
    clips de ses segments, ``index.bdmv``, ``MovieObject.bdmv``, et leurs copies ``BACKUP`` (libbluray s'y replie).
    ``[]`` pour un fichier ordinaire."""
    path = Path(path)
    if not is_bluray_playlist(path):
        return []
    try:
        effective = effective_playlist(path)
    except ValueError:
        effective = path
    titles = []
    for candidate in (path, effective):
        try:
            title = title_for_playlist(candidate)
        except OSError:  # illisible : protégée par son chemin, ses clips par la copie effective
            title = None
        if title is not None:
            titles.append(title)
    files: list[Path] = [path]
    for title in titles:  # MPLS demandée et MPLS que libbluray ouvre : clips de l'une et de l'autre
        bdmv = title.disc_root / "BDMV"
        own = [bdmv / "PLAYLIST" / title.playlist_path.name, bdmv / "index.bdmv", bdmv / "MovieObject.bdmv"]
        for segment in title.segments:
            own += [segment.path, bdmv / "CLIPINF" / f"{segment.clip_id}.clpi"]
        files += own + [bdmv / "BACKUP" / item.relative_to(bdmv) for item in own if "STREAM" not in item.parts]
    return list(dict.fromkeys(files))


def validate_bluray_source(path: Path | str) -> list[str]:
    path = Path(path)
    if not is_bluray_playlist(path):
        return []
    title = title_for_playlist(path)
    if title is None:
        return [f"Playlist Blu-ray invalide : {path}"]
    missing = [segment.path.name for segment in title.segments if not segment.path.is_file()]
    if missing:
        preview = ", ".join(missing[:5])
        if len(missing) > 5:
            preview += ", ..."
        return [f"Segments Blu-ray introuvables pour {path.name} : {preview}"]
    return []


__all__ = [
    "BluRaySegment",
    "BluRayStreamInfo",
    "BluRayTitle",
    "append_ffmpeg_input_args",
    "discover_titles",
    "ffmpeg_input_args",
    "ffprobe_input_args",
    "find_disc_root",
    "is_bluray_playlist",
    "playlist_id_from_path",
    "playlist_path_for",
    "title_for_playlist",
    "validate_bluray_source",
]
