"""Blu-ray BDMV/MPLS helpers.

Muxiveo keeps the selected ``.mpls`` path as the logical source path.  When an
external FFmpeg-family tool needs to read it, these helpers translate that path
to the libbluray protocol form: ``-playlist N -i bluray:/disc/root``.
"""

from __future__ import annotations

import re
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
                language = _decode_ascii(attr[3:6])
            elif kind in {"subtitle", "interactive_graphics", "pip_subtitle"} and len(attr) >= 5:
                language = _decode_ascii(attr[2:5])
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
    segments, streams = _parse_mpls_playitems(playlist_path, disc_root)
    return BluRayTitle(
        playlist_id=playlist_id,
        playlist_path=playlist_path,
        disc_root=disc_root,
        duration_s=sum(segment.duration_s for segment in segments),
        segments=segments,
        streams=streams,
    )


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


_M2TS_PACKET = 192

#: Analyse refusée sur une playlist dont le clip ne peut pas être lu directement.
UNSUPPORTED_ANALYSIS_PLAYLIST = ("Playlist Blu-ray de plusieurs segments ou ne couvrant qu'une partie de son clip : "
                                 "analyse non prise en charge ; remuxer d'abord la playlist.")


def _u32(data: bytes, offset: int) -> int:
    if offset < 0 or offset + 4 > len(data):
        raise ValueError("lecture hors du fichier")
    return int.from_bytes(data[offset:offset + 4], "big")


def whole_clip_of_playlist(path: Path | str) -> Path | None:
    """`.m2ts` d'une playlist dont l'unique PlayItem couvre son clip entier, ``None`` sinon.

    Conditions, lues dans la MPLS et la CLPI complètes : un seul PlayItem, sans angles multiples ; une seule
    séquence STC dans le clip, désignée par le PlayItem ; ``IN`` / ``OUT`` égaux aux bornes de présentation de
    cette séquence ; fichier de taille exactement ``number_of_source_packets`` × 192 ; aucun PES des flux que
    libbluray filtre aux bornes hors de ``IN``–``OUT`` (tête et queue relues, `_within_playitem_bounds`). Le
    clip présente alors exactement ce que présente la playlist : il se lit comme un fichier ordinaire (seek,
    durée). Résultat mémorisé par fichier (chemin, taille, date).
    """
    playlist = Path(path)
    if not is_bluray_playlist(playlist):
        return None
    disc_root = find_disc_root(playlist)
    if disc_root is None:
        return None
    try:
        mpls = playlist.read_bytes()
        if mpls[:4] != b"MPLS":
            return None
        start = _u32(mpls, 8)
        if start + 10 > len(mpls) or int.from_bytes(mpls[start + 6:start + 8], "big") != 1:
            return None
        item_len = int.from_bytes(mpls[start + 10:start + 12], "big")
        item = mpls[start + 10:start + 12 + item_len]
        if len(item) < 22 or len(item) != 2 + item_len:
            return None
        clip_id, codec_id = _decode_ascii(item[2:7]), _decode_ascii(item[7:11])
        if not re.fullmatch(r"\d{5}", clip_id) or codec_id != "M2TS" or item[12] & 0x10:
            return None
        ref_stc, in_ticks, out_ticks = item[13], _u32(item, 14), _u32(item, 18)
        clpi = (disc_root / "BDMV" / "CLIPINF" / f"{clip_id}.clpi").read_bytes()
        if clpi[:4] != b"HDMV":
            return None
        packets = _u32(clpi, 56)
        sequence = _u32(clpi, 8)
        sequence_end = sequence + 4 + _u32(clpi, sequence)
        if sequence_end > len(clpi) or sequence + 6 > len(clpi) or clpi[sequence + 5] != 1:
            return None
        atc = sequence + 6
        if atc + 6 + 14 > sequence_end or clpi[atc + 4] != 1 or clpi[atc + 5] != ref_stc:
            return None
        stc = atc + 6
        if (_u32(clpi, stc + 6), _u32(clpi, stc + 10)) != (in_ticks, out_ticks):
            return None
        clip = disc_root / "BDMV" / "STREAM" / f"{clip_id}.m2ts"
        stat = clip.stat()
        if packets <= 0 or stat.st_size != packets * _M2TS_PACKET:
            return None
        key = (str(clip), stat.st_size, stat.st_mtime_ns, in_ticks, out_ticks, tuple(sorted(_filtered_pids(item).items())))
        if key not in _BOUNDS_CACHE:
            _BOUNDS_CACHE[key] = _within_playitem_bounds(clip, _filtered_pids(item), in_ticks * 2, out_ticks * 2)
        if not _BOUNDS_CACHE[key]:
            return None
    except (OSError, ValueError):
        return None
    return clip


#: Contrôle des bornes mémorisé par (clip, taille, date, IN, OUT, PID filtrés).
_BOUNDS_CACHE: dict[tuple, bool] = {}
_BOUNDS_HEAD_BYTES = 256 * 1024 * 1024
_BOUNDS_TAIL_BYTES = 64 * 1024 * 1024
#: Tête relue jusqu'à ce que la vidéo dépasse IN de 5 s (90 kHz) : au-delà, un PES ne précède plus IN.
_BOUNDS_HEAD_MARGIN = 5 * 90_000


def _filtered_pids(item: bytes) -> dict[int, str]:
    """PID filtrés par libbluray aux bornes du PlayItem (``m2ts_filter``) : numérotation HDMV positionnelle
    d'après les nombres de flux de la STN (vidéo 0x1011…, audio 0x1100…, PG 0x1200…, IG 0x1400…) ; l'EL
    Dolby Vision n'en fait pas partie."""
    counts = item[38:42] if len(item) >= 42 else b"\0\0\0\0"
    pids: dict[int, str] = {}
    for base, count, kind in ((0x1011, counts[0], "video"), (0x1100, counts[1], "audio"),
                              (0x1200, counts[2], "pg"), (0x1400, counts[3], "ig")):
        pids.update({base + index: kind for index in range(count)})
    return pids


def _pes_pts(packet: bytes) -> int | None:
    """PTS (90 kHz) de l'en-tête PES d'un paquet M2TS de début de PES, ``None`` s'il n'en porte pas."""
    flags = packet[7]
    offset = 8 + (1 + packet[8] if flags & 0x20 else 0)
    header = packet[offset:]
    if len(header) < 14 or header[:3] != b"\0\0\1" or header[3] in (0xBE, 0xBF) or not header[7] & 0x80:
        return None
    b = header[9:14]
    return ((b[0] >> 1) & 0x07) << 30 | b[1] << 22 | (b[2] >> 1) << 15 | b[3] << 7 | b[4] >> 1


def _pes_starts(handle, start: int, end: int, pids: dict[int, str]):
    """(PID, PTS) des débuts de PES des ``pids`` entre ``start`` et ``end``, dans l'ordre du fichier."""
    handle.seek(start)
    position = start
    while position < end:
        data = handle.read(min(8 * 1024 * 1024, end - position) // _M2TS_PACKET * _M2TS_PACKET)
        if not data:
            return
        for offset in range(0, len(data), _M2TS_PACKET):
            packet = data[offset:offset + _M2TS_PACKET]
            if packet[4] != 0x47 or not packet[5] & 0x40:
                continue
            pid = (packet[5] & 0x1F) << 8 | packet[6]
            if pid in pids and packet[7] & 0x10:
                yield pid, _pes_pts(packet)
        position += len(data)


def _within_playitem_bounds(clip: Path, pids: dict[int, str], in_pts: int, out_pts: int) -> bool:
    """Aucun PES des flux filtrés par libbluray hors de [IN, OUT] : libbluray n'écarterait rien du clip.

    Tête : premier PES daté de chaque flux ≥ IN (libbluray écarte ce qui précède le premier PES dans la plage),
    relue jusqu'à 5 s de vidéo au-delà de IN. Queue (64 Mio) : aucun PES audio / vidéo après OUT, aucun PES PG /
    IG à OUT ou après.
    """
    size = clip.stat().st_size
    with clip.open("rb") as handle:
        seen: set[int] = set()
        for pid, pts in _pes_starts(handle, 0, min(size, _BOUNDS_HEAD_BYTES), pids):
            if pts is None or pid in seen:
                continue
            if pts < in_pts:
                return False
            seen.add(pid)
            if pids[pid] == "video" and pts >= in_pts + _BOUNDS_HEAD_MARGIN and len(seen) == len(pids):
                break
        tail = max(0, size - _BOUNDS_TAIL_BYTES) // _M2TS_PACKET * _M2TS_PACKET
        for pid, pts in _pes_starts(handle, tail, size, pids):
            if pts is None:
                continue
            if pts > out_pts or (pids[pid] in {"pg", "ig"} and pts >= out_pts):
                return False
    return True


def analysis_source(path: Path | str) -> Path:
    """Fichier lu par une analyse (synchro, forme d'onde, écoute) : le clip d'une playlist qui le couvre entier.

    Lecture directe du `.m2ts` : mêmes octets que la playlist, seek et durée fiables (``bluray:`` ne donne ni
    durée ni seek temporel sûr). Autre playlist : ``ValueError`` (analyse non prise en charge). Autre fichier :
    inchangé.
    """
    path = Path(path)
    if not is_bluray_playlist(path):
        return path
    clip = whole_clip_of_playlist(path)
    if clip is None:
        raise ValueError(UNSUPPORTED_ANALYSIS_PLAYLIST)
    return clip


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
