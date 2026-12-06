"""Relevé indépendant de FFmpeg sur les octets livrés par libbluray : PES, empreintes, continuité, neutralisations.

Analyse vectorisée (numpy) des en-têtes TS des seuls PID de la passe, PES réassemblés pour ces PID. Le relevé est
écrit en flux sur disque (enregistrements compacts) : un film entier n'est jamais gardé en mémoire.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import struct
from typing import BinaryIO, Iterator
import zlib

import numpy as np

from core.bluray_p7.clip import ALIGNED_UNIT, M2TS_PACKET

#: Fenêtre de lecture : unités alignées entières (≈ 8 Mio).
WINDOW = ALIGNED_UNIT * 1365
NULL_PID = 0x1FFF
#: Paquets livrés en 0x1FFF au-delà desquels la relecture ponctuelle est jugée indéterminée (refus).
MAX_NULL_PACKETS = 2_000_000

RECORD = np.dtype([
    ("spn", "<u8"), ("pts", "<i8"), ("dts", "<i8"), ("size", "<u4"), ("adler", "<u4"), ("flags", "<u2"),
    ("ext", "<i2"),
])
#: ``flags`` : PES malformé (en-tête invalide, longueur incohérente).
MALFORMED = 1
_COLUMNS = np.arange(M2TS_PACKET, dtype=np.int16)


def _timestamp(raw: bytes, position: int) -> int:
    b = raw[position:position + 5]
    return ((b[0] >> 1) & 0x07) << 30 | b[1] << 22 | (b[2] >> 1) << 15 | b[3] << 7 | b[4] >> 1


def parse_pes_header(raw: bytes) -> tuple[int, int, int, int, str]:
    """(PTS, DTS, longueur d'en-tête, extension d'identifiant de flux, défaut) ; -1 = absent."""
    if len(raw) < 9 or raw[:3] != b"\0\0\1":
        return -1, -1, 0, -1, "code de début absent"
    if raw[3] in (0xBE, 0xBF):
        return -1, -1, 6, -1, ""
    flags, header_length = raw[7], raw[8]
    end = 9 + header_length
    if len(raw) < end:
        return -1, -1, 0, -1, "en-tête tronqué"
    pts = dts = -1
    position = 9
    if flags & 0x80:
        if position + 5 > end:
            return -1, -1, end, -1, "PTS hors de l'en-tête"
        pts = _timestamp(raw, position)
        position += 5
        if flags & 0x40:
            if position + 5 > end:
                return -1, -1, end, -1, "DTS hors de l'en-tête"
            dts = _timestamp(raw, position)
            position += 5
    elif flags & 0x40:
        return -1, -1, end, -1, "DTS sans PTS"
    position += (6 if flags & 0x20 else 0) + (3 if flags & 0x10 else 0) + (1 if flags & 0x08 else 0)
    position += (1 if flags & 0x04 else 0) + (2 if flags & 0x02 else 0)
    extension = -1
    if flags & 0x01 and position < end:
        extension_flags = raw[position]
        position += 1
        position += (16 if extension_flags & 0x80 else 0)
        if extension_flags & 0x40 and position < end:
            position += 1 + raw[position]
        position += (2 if extension_flags & 0x20 else 0) + (2 if extension_flags & 0x10 else 0)
        if extension_flags & 0x01 and position + 1 < end:
            if raw[position] & 0x7F:
                extension = raw[position + 1] & 0x7F
    if position > end:
        return -1, -1, end, -1, "extension hors de l'en-tête"
    return pts, dts, end, extension, ""


def annexb_nals(data: bytes) -> Iterator[bytes]:
    """NAL d'un flux annexe B, séparées aux codes de début, zéros de fin retirés."""
    starts = []
    index = data.find(b"\0\0\1")
    while index >= 0:
        starts.append(index + 3)
        index = data.find(b"\0\0\1", index + 3)
    for rank, start in enumerate(starts):
        end = starts[rank + 1] - 3 if rank + 1 < len(starts) else len(data)
        nal = data[start:end].rstrip(b"\0")
        if nal:
            yield nal


def update_nal_digest(digest: "hashlib.blake2b", nal: bytes) -> None:
    """Représentation commune des NAL : longueur sur 4 octets puis NAL (comme un MKV à préfixes de 4)."""
    digest.update(len(nal).to_bytes(4, "big"))
    digest.update(nal)


@dataclass
class PidSurvey:
    """Relevé d'un PID : enregistrements PES sur disque, empreintes, défauts de transport."""

    pid: int
    records_path: Path
    video: bool
    keep_payloads: bool
    count: int = 0
    digests: dict[int, "hashlib.blake2b"] = field(default_factory=dict)
    nal_count: int = 0
    continuity_errors: list[int] = field(default_factory=list)
    transport_errors: list[int] = field(default_factory=list)
    malformed: list[tuple[int, str]] = field(default_factory=list)
    last_cc: int | None = None
    #: Premier PES livré porteur d'un PTS : (rang du paquet, PTS) — sondage adaptatif (E2).
    first: tuple[int, int] | None = None
    _pending: list[tuple] = field(default_factory=list)
    _buffer: bytearray = field(default_factory=bytearray)
    _spn: int = -1
    _handle: BinaryIO | None = None
    _payloads: BinaryIO | None = None

    def records(self) -> np.ndarray:
        """Enregistrements PES (ordre du fichier) ; lus depuis le disque après :meth:`StreamSurvey.close`."""
        if not self.records_path.exists() or not self.count:
            return np.zeros(0, dtype=RECORD)
        return np.fromfile(self.records_path, dtype=RECORD)

    def digest(self, group: int = 0) -> str:
        found = self.digests.get(group)
        return found.hexdigest() if found is not None else hashlib.blake2b(digest_size=32).hexdigest()


class StreamSurvey:
    """Relevé incrémental : :meth:`feed` reçoit les fenêtres livrées dans l'ordre, :meth:`close` termine."""

    def __init__(self, work_dir: Path, pids: dict[int, str], *, payload_pids: set[int] | None = None,
                 groups: dict[int, dict[int, int]] | None = None, lpcm_pids: set[int] | None = None) -> None:
        """``pids`` : PID → nature (``video`` : empreinte sur les NAL normalisées ; autre : charge concaténée).
        ``groups`` : PID → extension d'identifiant de flux → flux démultiplexé (un PID TrueHD + AC-3 donne deux
        flux ; défaut : un seul flux par PID, extensions entrelacées comme DTS-HD). ``payload_pids`` : PID dont
        les PES sont conservés en entier (référence PGS)."""
        from core.bluray_p7.lpcm import LpcmReference

        self.work_dir = work_dir
        self.groups = groups or {}
        #: Référence LPCM décodée indépendamment (D8), par PID converti en FLAC.
        self.lpcm = {pid: LpcmReference() for pid in (lpcm_pids or set())}
        keep = payload_pids or set()
        self.pids = {
            pid: PidSurvey(pid, work_dir / f"survey-{pid:04x}.bin", kind == "video", pid in keep)
            for pid, kind in pids.items()
        }
        self._pid_array = np.array(sorted(pids), dtype=np.int32)
        self.packets = 0
        self.encrypted_units: list[int] = []
        self.sync_losses: list[int] = []
        self.null_packets: list[np.ndarray] = []
        self.null_count = 0
        self.head = b""
        self._tail: list[bytes] = []
        self._closed = False

    # -- alimentation -------------------------------------------------------------------------------------
    def feed(self, raw: bytes) -> None:
        if len(raw) % M2TS_PACKET:
            raise ValueError("fenêtre non alignée sur les paquets")
        count = len(raw) // M2TS_PACKET
        if not count:
            return
        if not self.head:
            self.head = raw[:WINDOW]
        self._tail.append(raw)
        while sum(len(part) for part in self._tail) - len(self._tail[0]) >= WINDOW:
            self._tail.pop(0)
        array = np.frombuffer(raw, dtype=np.uint8, count=count * M2TS_PACKET).reshape(count, M2TS_PACKET)
        base = self.packets
        if self.packets % 32 == 0:
            units = np.flatnonzero(array[::32, 0] & 0xC0)
            if units.size and len(self.encrypted_units) < 64:
                self.encrypted_units.extend((base + 32 * units[:64]).tolist())
        lost = np.flatnonzero(array[:, 4] != 0x47)
        if lost.size and len(self.sync_losses) < 64:
            self.sync_losses.extend((base + lost[:64]).tolist())
        pid = ((array[:, 5].astype(np.int32) & 0x1F) << 8) | array[:, 6]
        nulls = np.flatnonzero(pid == NULL_PID)
        if nulls.size:
            self.null_count += int(nulls.size)
            if self.null_count <= MAX_NULL_PACKETS:
                self.null_packets.append((base + nulls).astype(np.uint64))
        selected = np.isin(pid, self._pid_array)
        if selected.any():
            for value in np.unique(pid[selected]).tolist():
                self._feed_pid(self.pids[value], array, np.flatnonzero(pid == value), base)
        self.packets += count

    def _feed_pid(self, survey: PidSurvey, array: np.ndarray, rows: np.ndarray, base: int) -> None:
        header = array[rows]
        transport_error = np.flatnonzero(header[:, 5] & 0x80)
        if transport_error.size and len(survey.transport_errors) < 64:
            survey.transport_errors.extend((base + rows[transport_error]).tolist())
        control = (header[:, 7] >> 4) & 3
        has_payload = (control & 1) == 1
        adaptation = (control & 2) != 0
        offset = np.where(adaptation, 9 + header[:, 8].astype(np.int16), 8).astype(np.int16)
        bad_adaptation = adaptation & (header[:, 8] > 183)
        if bad_adaptation.any():
            survey.malformed.append((int(base + rows[np.flatnonzero(bad_adaptation)[0]]), "adaptation invalide"))
        keep = has_payload & ~bad_adaptation
        cc = (header[:, 7] & 0x0F).astype(np.int16)[keep]
        if cc.size:
            previous = np.concatenate(([survey.last_cc], cc[:-1])) if survey.last_cc is not None else cc[:-1]
            following = cc if survey.last_cc is not None else cc[1:]
            breaks = np.flatnonzero((following - previous) % 16 != 1)
            if breaks.size and len(survey.continuity_errors) < 64:
                shift = 0 if survey.last_cc is not None else 1
                survey.continuity_errors.extend((base + rows[keep][breaks + shift]).tolist())
            survey.last_cc = int(cc[-1])
        rows, header, offset = rows[keep], header[keep], offset[keep]
        if not rows.size:
            return
        payload = header[_COLUMNS[None, :] >= offset[:, None]].tobytes()
        lengths = (M2TS_PACKET - offset).astype(np.int64)
        starts = np.concatenate(([0], np.cumsum(lengths)[:-1]))
        unit_start = (header[:, 5] & 0x40) != 0
        previous = 0
        for position, row in zip(starts[unit_start].tolist(), rows[unit_start].tolist()):
            if survey._spn >= 0:
                survey._buffer += payload[previous:position]
            self._finish(survey)
            survey._spn = base + row
            previous = position
        if survey._spn >= 0:
            survey._buffer += payload[previous:]

    def _finish(self, survey: PidSurvey) -> None:
        if survey._spn < 0:
            return
        data = bytes(survey._buffer)
        survey._buffer = bytearray()
        spn, survey._spn = survey._spn, -1
        pts, dts, header_length, extension, defect = parse_pes_header(data)
        declared = int.from_bytes(data[4:6], "big") if len(data) >= 6 else 0
        if not defect and declared and declared + 6 != len(data):
            defect = f"longueur annoncée {declared + 6} ≠ {len(data)}"
        payload = data[header_length:] if header_length else b""
        flags = MALFORMED if defect else 0
        if defect and len(survey.malformed) < 64:
            survey.malformed.append((spn, defect))
        group = self.groups.get(survey.pid, {}).get(extension, 0)
        digest = survey.digests.setdefault(group, hashlib.blake2b(digest_size=32))
        if survey.video:
            for nal in annexb_nals(payload):
                update_nal_digest(digest, nal)
                survey.nal_count += 1
        else:
            digest.update(payload)
        # adler32 initialisé à 0, comme framecrc (repère de localisation seulement, l'empreinte forte tranche).
        reference = self.lpcm.get(survey.pid)
        if reference is not None and not defect:
            reference.feed_pes(payload)
        if survey.first is None and pts >= 0:
            survey.first = (spn, pts)
        survey._pending.append((spn, pts, dts, len(payload), zlib.adler32(payload, 0), flags, extension))
        if survey.keep_payloads:
            if survey._payloads is None:
                survey._payloads = (self.work_dir / f"pes-{survey.pid:04x}.bin").open("wb")
            survey._payloads.write(struct.pack("<QqqI", spn, pts, dts, len(payload)) + payload)
        survey.count += 1
        if len(survey._pending) >= 4096:
            self._flush(survey)

    @staticmethod
    def _flush(survey: PidSurvey) -> None:
        if not survey._pending:
            return
        if survey._handle is None:
            survey._handle = survey.records_path.open("wb")
        np.array(survey._pending, dtype=RECORD).tofile(survey._handle)
        survey._pending.clear()

    def close(self) -> None:
        """Termine les PES en cours et ferme les fichiers du relevé."""
        if self._closed:
            return
        self._closed = True
        for survey in self.pids.values():
            self._finish(survey)
            self._flush(survey)
            for handle in (survey._handle, survey._payloads):
                if handle is not None:
                    handle.close()

    # -- résultats ----------------------------------------------------------------------------------------
    @property
    def delivered_bytes(self) -> int:
        return self.packets * M2TS_PACKET

    @property
    def tail(self) -> bytes:
        joined = b"".join(self._tail)
        return joined[-WINDOW:]

    def null_positions(self) -> np.ndarray:
        """Rangs (paquets) des paquets livrés en 0x1FFF, dans l'ordre."""
        if not self.null_packets:
            return np.zeros(0, dtype=np.uint64)
        return np.concatenate(self.null_packets)


def iter_pes_payloads(path: Path) -> Iterator[tuple[int, int, int, bytes]]:
    """PES conservés d'un PID (référence PGS) : (paquet, PTS, DTS, charge) dans l'ordre du fichier."""
    with path.open("rb") as handle:
        while head := handle.read(28):
            spn, pts, dts, size = struct.unpack("<QqqI", head)
            yield spn, pts, dts, handle.read(size)
