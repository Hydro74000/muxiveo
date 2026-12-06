"""Éligibilité d'une playlist Blu-ray à la lecture unique : un PlayItem couvrant tout son clip, en clair."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from threading import Event

from core.bluray import (
    BluRayTitle, find_disc_root, playlist_id_from_path, require_bluray_opens, title_for_playlist,
)

#: Paquet source M2TS : en-tête TP_extra (4 octets) + paquet TS (188 octets).
M2TS_PACKET = 192
#: Unité alignée (32 paquets, AACS § 3.10) : le chiffrement se signale sur l'en-tête de son premier paquet.
ALIGNED_UNIT = 32 * M2TS_PACKET
#: Unités alignées contrôlées en tête avant la passe (toutes le sont ensuite pendant la lecture unique).
_HEAD_UNITS = 64

BASE_ONLY = "choisissez « Remux HDR10, base seule »"


class IneligiblePlaylist(ValueError):
    """Playlist non éligible à la lecture unique : motif destiné à l'utilisateur (« base seule » proposée)."""


@dataclass(frozen=True)
class StcSequence:
    pcr_pid: int
    spn_stc_start: int
    presentation_start: int  # 45 kHz
    presentation_end: int  # 45 kHz


@dataclass(frozen=True)
class ClipInfo:
    number_of_source_packets: int
    atc_sequences: int
    offset_stc_id: int
    stc: tuple[StcSequence, ...]


@dataclass(frozen=True)
class PlayItemInfo:
    clip_id: str
    codec_id: str
    multi_angle: bool
    ref_to_stc_id: int
    in_ticks: int  # 45 kHz
    out_ticks: int  # 45 kHz


@dataclass(frozen=True)
class EligibleClip:
    """Playlist éligible : identité des fichiers lus et bornes du PlayItem (45 kHz)."""

    title: BluRayTitle
    playlist: Path
    playlist_id: int
    disc_root: Path
    m2ts: Path
    clpi: Path
    in_ticks: int
    out_ticks: int
    source_packets: int

    @property
    def in_90k(self) -> int:
        return self.in_ticks * 2

    @property
    def out_90k(self) -> int:
        return self.out_ticks * 2

    @property
    def size_bytes(self) -> int:
        return self.source_packets * M2TS_PACKET


def _u8(data: bytes, offset: int) -> int:
    if not 0 <= offset < len(data):
        raise ValueError("lecture hors du fichier")
    return data[offset]


def _u16(data: bytes, offset: int) -> int:
    if offset < 0 or offset + 2 > len(data):
        raise ValueError("lecture hors du fichier")
    return int.from_bytes(data[offset:offset + 2], "big")


def _u32(data: bytes, offset: int) -> int:
    if offset < 0 or offset + 4 > len(data):
        raise ValueError("lecture hors du fichier")
    return int.from_bytes(data[offset:offset + 4], "big")


def parse_clpi(data: bytes) -> ClipInfo:
    """CLPI lue entièrement : blocs annoncés dans le fichier et dans l'ordre, SequenceInfo complète.

    ``ValueError`` si le fichier est tronqué ou incohérent (une CLPI coupée juste après le compteur de séquences
    ne rend pas une séquence fictive).
    """
    if len(data) < 60 or data[:4] != b"HDMV":
        raise ValueError("en-tête CLPI absent")
    addresses = [_u32(data, offset) for offset in (8, 12, 16, 20, 24)]
    sequence, program, cpi, clip_mark, extension = addresses
    present = [address for address in addresses if address]
    if not (40 <= sequence < program < cpi) or present != sorted(present):
        raise ValueError("blocs CLPI désordonnés")
    for start, following in zip(present, [*present[1:], len(data)]):
        if start + 4 > len(data) or start + 4 + _u32(data, start) > following:
            raise ValueError("bloc CLPI hors du fichier")
    if 40 + 4 + _u32(data, 40) > sequence:
        raise ValueError("ClipInfo hors de son bloc")
    del clip_mark, extension
    packets = _u32(data, 56)
    end = sequence + 4 + _u32(data, sequence)
    position = sequence + 5
    atc_count = _u8(data, position)
    position += 1
    stc: list[StcSequence] = []
    offset_stc_id = 0
    for atc in range(atc_count):
        stc_count = _u8(data, position + 4)
        if atc == 0:
            offset_stc_id = _u8(data, position + 5)
        position += 6
        for _ in range(stc_count):
            if position + 14 > end:
                raise ValueError("SequenceInfo tronquée")
            stc.append(StcSequence(_u16(data, position), _u32(data, position + 2), _u32(data, position + 6),
                                   _u32(data, position + 10)))
            position += 14
    if position > end:
        raise ValueError("SequenceInfo tronquée")
    return ClipInfo(packets, atc_count, offset_stc_id, tuple(stc))


def parse_single_play_item(data: bytes) -> PlayItemInfo:
    """Unique PlayItem de la MPLS (``ValueError`` si elle en déclare un nombre différent ou s'il déborde)."""
    if len(data) < 20 or data[:4] != b"MPLS":
        raise ValueError("en-tête MPLS absent")
    start = _u32(data, 8)
    if _u32(data, start) + start + 4 > len(data):
        raise ValueError("PlayList hors du fichier")
    if _u16(data, start + 6) != 1:
        raise ValueError("plusieurs PlayItems")
    position = start + 10
    length = _u16(data, position)
    item = data[position:position + 2 + length]
    if len(item) < 22 or len(item) != 2 + length:
        raise ValueError("PlayItem tronqué")
    flags = _u16(item, 11)
    return PlayItemInfo(
        clip_id=item[2:7].decode("ascii", "replace"), codec_id=item[7:11].decode("ascii", "replace"),
        multi_angle=bool((flags >> 4) & 1), ref_to_stc_id=item[13], in_ticks=_u32(item, 14), out_ticks=_u32(item, 18),
    )


def _concordant_copy(primary: Path, backup: Path, label: str) -> Path:
    """Fichier lu : l'unique copie présente, ou la principale si sa copie ``BACKUP`` lui est identique."""
    if primary.is_file() and backup.is_file():
        if primary.read_bytes() != backup.read_bytes():
            raise IneligiblePlaylist(
                f"Dolby Vision Blu-ray : copies divergentes de {label} ({primary.name} et sa copie BACKUP), la "
                f"playlist lue par libbluray ne peut pas être établie ; {BASE_ONLY}.")
        return primary
    if primary.is_file():
        return primary
    if backup.is_file():
        return backup
    raise IneligiblePlaylist(f"Dolby Vision Blu-ray : {label} {primary.name} absente ; {BASE_ONLY}.")


def check_clear_head(m2ts: Path, units: int = _HEAD_UNITS) -> None:
    """Premières unités alignées en clair : synchronisation 0x47 de chaque paquet, indicateur de copie nul."""
    with m2ts.open("rb") as handle:
        data = handle.read(units * ALIGNED_UNIT)
    for offset in range(0, len(data) - len(data) % M2TS_PACKET, M2TS_PACKET):
        if data[offset + 4] != 0x47 or (offset % ALIGNED_UNIT == 0 and data[offset] & 0xC0):
            raise IneligiblePlaylist(f"Dolby Vision Blu-ray : clip {m2ts.name} chiffré ou illisible ; {BASE_ONLY}.")


def check_eligibility(source: Path, *, ffprobe: str, cancel_event: Event | None = None) -> EligibleClip:
    """Contrôles d'éligibilité avant la passe (plan, « Condition d'éligibilité ») ; ``IneligiblePlaylist`` sinon."""
    source = Path(source)
    root = find_disc_root(source)
    playlist_id = playlist_id_from_path(source)
    if root is None or playlist_id is None:
        raise IneligiblePlaylist(f"Playlist Blu-ray invalide : {source}")
    name = f"{playlist_id:05d}.mpls"
    playlist = _concordant_copy(root / "BDMV" / "PLAYLIST" / name, root / "BDMV" / "BACKUP" / "PLAYLIST" / name,
                                "la playlist")
    try:
        require_bluray_opens(ffprobe, playlist, cancel_event=cancel_event)
    except ValueError as exc:
        raise IneligiblePlaylist(f"{exc} ; {BASE_ONLY}.") from exc
    try:
        item = parse_single_play_item(playlist.read_bytes())
    except (OSError, ValueError) as exc:
        raise IneligiblePlaylist(f"Dolby Vision Blu-ray : playlist {name} hors périmètre ({exc}) ; {BASE_ONLY}.") from exc
    if item.codec_id != "M2TS" or not item.clip_id.isdigit() or item.multi_angle:
        raise IneligiblePlaylist(f"Dolby Vision Blu-ray : PlayItem à angles multiples ou clip non M2TS ; {BASE_ONLY}.")
    clpi = _concordant_copy(root / "BDMV" / "CLIPINF" / f"{item.clip_id}.clpi",
                            root / "BDMV" / "BACKUP" / "CLIPINF" / f"{item.clip_id}.clpi", "l'information de clip")
    try:
        info = parse_clpi(clpi.read_bytes())
    except (OSError, ValueError) as exc:
        raise IneligiblePlaylist(f"Dolby Vision Blu-ray : CLPI {clpi.name} illisible ({exc}) ; {BASE_ONLY}.") from exc
    if info.atc_sequences != 1 or len(info.stc) != 1 or item.ref_to_stc_id != info.offset_stc_id:
        raise IneligiblePlaylist(
            f"Dolby Vision Blu-ray : clip {item.clip_id} de plusieurs séquences temporelles ; {BASE_ONLY}.")
    sequence = info.stc[0]
    if (item.in_ticks, item.out_ticks) != (sequence.presentation_start, sequence.presentation_end):
        raise IneligiblePlaylist(
            f"Dolby Vision Blu-ray : la playlist ne lit qu'une partie du clip {item.clip_id} ; {BASE_ONLY}.")
    m2ts = root / "BDMV" / "STREAM" / f"{item.clip_id}.m2ts"
    try:
        size = m2ts.stat().st_size
    except OSError as exc:
        raise IneligiblePlaylist(f"Dolby Vision Blu-ray : clip {m2ts.name} absent ; {BASE_ONLY}.") from exc
    if size != info.number_of_source_packets * M2TS_PACKET:
        raise IneligiblePlaylist(
            f"Dolby Vision Blu-ray : taille du clip {m2ts.name} différente de celle annoncée par sa CLPI ; "
            f"{BASE_ONLY}.")
    try:
        check_clear_head(m2ts)
    except OSError as exc:
        raise IneligiblePlaylist(f"Dolby Vision Blu-ray : clip {m2ts.name} illisible ; {BASE_ONLY}.") from exc
    title = title_for_playlist(playlist)
    if title is None or len(title.segments) != 1:
        raise IneligiblePlaylist(f"Playlist Blu-ray invalide : {playlist}")
    return EligibleClip(title, playlist, playlist_id, root, m2ts, clpi, item.in_ticks, item.out_ticks,
                        info.number_of_source_packets)
