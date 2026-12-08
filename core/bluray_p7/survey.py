"""Relevé indépendant de FFmpeg sur les octets livrés par libbluray : PES, empreintes, continuité, neutralisations.

Analyse vectorisée (numpy) des en-têtes TS, PES réassemblés pour les seuls PID de la passe. Le relevé est écrit en
flux sur disque (enregistrements compacts) : un film entier n'est jamais gardé en mémoire. Pour chaque PID du filtre
de libbluray, les débuts de PES livrés sont aussi consignés avec l'instant que lit le filtre (contrôle exact des
neutralisations, :mod:`core.bluray_p7.neutralized`).
"""
from __future__ import annotations

from collections import deque
import copy
from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import struct
import threading
from typing import Any, BinaryIO, Callable, Iterable, Iterator, NoReturn
import zlib

import numpy as np

from core.bluray_p7.audio_frames import SplitState, split_units
from core.bluray_p7.clip import ALIGNED_UNIT, M2TS_PACKET

#: Fenêtre de lecture : unités alignées entières (≈ 8 Mio).
WINDOW = ALIGNED_UNIT * 1365
NULL_PID = 0x1FFF
#: Ruptures de continuité consignées par PID au-delà desquelles le relevé se déclare saturé (refus).
MAX_BREAKS = 100_000
#: Taille d'un PES au-delà de laquelle il est déclaré malformé (début suivant absent) : mémoire bornée.
MAX_PES_BYTES = 64 * 1024 * 1024

RECORD = np.dtype([
    ("spn", "<u8"), ("pts", "<i8"), ("dts", "<i8"), ("size", "<u4"), ("adler", "<u4"), ("flags", "<u2"),
    ("ext", "<i2"), ("csize", "<u4"), ("units", "<u2"), ("samples", "<u4"), ("rate", "<u4"),
])
#: ``flags`` : PES malformé (en-tête invalide, longueur incohérente, PTS absent là où le flux l'exige).
MALFORMED = 1
#: ``flags`` : PES PGS ouvrant un jeu d'affichage (segment PCS en tête).
COMPOSITION = 2
#: Débuts de PES livrés d'un PID du filtre : instant lu par libbluray (-1 : aucun), drapeaux ``PUSI_*``.
PUSI = np.dtype([("spn", "<u8"), ("pid", "<u2"), ("pts", "<i8"), ("flags", "<u1")])
#: libbluray n'examine pas ce début (erreur de transport, sans charge, champ d'adaptation trop long).
PUSI_SKIPPED = 1
#: Instant que libbluray lirait au-delà du paquet (en-tête PES coupé) : neutralisation non vérifiable.
PUSI_INDETERMINATE = 2
_VALID_STREAM_IDS = frozenset({0xBD, 0xBE, 0xBF, 0xFD, *range(0xC0, 0xF0)})


def _timestamp(raw: bytes, position: int, prefix: int) -> int | None:
    """Horodatage 33 bits ; ``None`` si les bits de marquage ou le préfixe sont faux."""
    b = raw[position:position + 5]
    if (b[0] >> 4) != prefix or not (b[0] & 1 and b[2] & 1 and b[4] & 1):
        return None
    return ((b[0] >> 1) & 0x07) << 30 | b[1] << 22 | (b[2] >> 1) << 15 | b[3] << 7 | b[4] >> 1


def parse_pes_header(raw: bytes) -> tuple[int, int, int, int, str]:
    """(PTS, DTS, longueur d'en-tête, extension d'identifiant de flux, défaut) ; -1 = absent.

    Contrôles : code de début, identifiant de flux, bits « 10 », marquages des horodatages, champs annoncés
    contenus dans l'en-tête, octets de bourrage à 0xFF.
    """
    if len(raw) < 9 or raw[:3] != b"\0\0\1":
        return -1, -1, 0, -1, "code de début absent"
    if raw[3] not in _VALID_STREAM_IDS:
        return -1, -1, 0, -1, f"identifiant de flux 0x{raw[3]:02x} inattendu"
    if raw[3] in (0xBE, 0xBF):
        return -1, -1, 6, -1, ""
    if raw[6] & 0xC0 != 0x80:
        return -1, -1, 0, -1, "marquage de l'en-tête PES invalide"
    flags, header_length = raw[7], raw[8]
    end = 9 + header_length
    if len(raw) < end:
        return -1, -1, 0, -1, "en-tête tronqué"
    pts = dts = -1
    position = 9
    if flags & 0x80:
        if position + 5 > end:
            return -1, -1, end, -1, "PTS hors de l'en-tête"
        found = _timestamp(raw, position, 3 if flags & 0x40 else 2)
        if found is None:
            return -1, -1, end, -1, "PTS mal marqué"
        pts = found
        position += 5
        if flags & 0x40:
            if position + 5 > end:
                return -1, -1, end, -1, "DTS hors de l'en-tête"
            found = _timestamp(raw, position, 1)
            if found is None:
                return -1, -1, end, -1, "DTS mal marqué"
            dts = found
            position += 5
    elif flags & 0x40:
        return -1, -1, end, -1, "DTS sans PTS"
    position += (6 if flags & 0x20 else 0) + (3 if flags & 0x10 else 0) + (1 if flags & 0x08 else 0)
    position += (1 if flags & 0x04 else 0) + (2 if flags & 0x02 else 0)
    extension = -1
    if flags & 0x01:
        if position >= end:
            return -1, -1, end, -1, "extension hors de l'en-tête"
        # Bits réservés de l'extension non contrôlés : les disques réels les écrivent à 0 (norme : « 111 »).
        extension_flags = raw[position]
        position += 1
        position += (16 if extension_flags & 0x80 else 0)
        if extension_flags & 0x40:
            if position >= end:
                return -1, -1, end, -1, "extension hors de l'en-tête"
            position += 1 + raw[position]
        position += (2 if extension_flags & 0x20 else 0) + (2 if extension_flags & 0x10 else 0)
        if extension_flags & 0x01:
            if position + 2 > end:
                return -1, -1, end, -1, "extension hors de l'en-tête"
            if not raw[position] & 0x80:
                return -1, -1, end, -1, "marquage de l'extension PES 2 invalide"
            length = raw[position] & 0x7F
            if position + 1 + length > end:
                return -1, -1, end, -1, "extension hors de l'en-tête"
            if length and raw[position + 1] & 0x80 == 0:
                extension = raw[position + 1] & 0x7F
            position += 1 + length
    if position > end:
        return -1, -1, end, -1, "champs hors de l'en-tête"
    if any(byte != 0xFF for byte in raw[position:end]):
        return -1, -1, end, -1, "bourrage de l'en-tête PES invalide"
    return pts, dts, end, extension, ""


def libbluray_pts(rows: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Instant lu par le filtre de libbluray sur des paquets de début de PES (``_filter_es_pts``) et drapeaux.

    Même lecture que ``m2ts_filter.c`` : charge après le champ d'adaptation, code de début, longueur ≥ 9,
    identifiant ≠ 0xBF et PTS annoncé ; -1 sinon. ``PUSI_SKIPPED`` : début non examiné par libbluray.
    """
    tp_error = (rows[:, 5] & 0x80) != 0
    payload = (rows[:, 7] & 0x10) != 0
    adaptation = (rows[:, 7] & 0x20) != 0
    offset = np.where(adaptation, rows[:, 8].astype(np.int32) + 5, 4)
    skipped = tp_error | ~payload | (offset >= 188)
    start = 4 + np.minimum(offset, 187)
    length = 188 - offset
    index = np.minimum(start[:, None] + np.arange(14)[None, :], M2TS_PACKET - 1)
    head = np.take_along_axis(rows, index, axis=1).astype(np.int64)
    readable = (head[:, 0] == 0) & (head[:, 1] == 0) & (head[:, 2] == 1) & (length >= 9) & (head[:, 3] != 0xBF) \
        & ((head[:, 7] & 0x80) != 0)
    beyond = readable & (start + 14 > M2TS_PACKET)
    pts = ((head[:, 9] & 0x0E) << 29) | (head[:, 10] << 22) | ((head[:, 11] & 0xFE) << 14) | (head[:, 12] << 7) \
        | ((head[:, 13] & 0xFE) >> 1)
    pts = np.where(readable, pts, -1)
    flags = np.where(skipped, PUSI_SKIPPED, 0) | np.where(beyond & ~skipped, PUSI_INDETERMINATE, 0)
    return pts, flags.astype(np.uint8)


#: Taille des blocs de la recherche des codes de début.
_SCAN_BYTES = 1024 * 1024
#: Octets en attente de hachage, travail en cours et objets retenus compris (mémoire bornée).
_HASH_QUEUE_BYTES = 64 * 1024 * 1024
#: Lot de morceaux remis au fil des empreintes : au plus tant de morceaux ou d'octets (PES à NAL innombrables).
_HASH_BATCH_PARTS = 2048
_HASH_BATCH_BYTES = 4 * 1024 * 1024
#: Au-delà de tant de morceaux, un lot est réuni en un seul tampon (copie) plutôt que retenu NAL par NAL.
_HASH_JOIN_PARTS = 64
#: Octets comptés pour chaque morceau retenu (vue mémoire, préfixe de longueur).
_HASH_PART_OVERHEAD = 256


def iter_annexb_nal_spans(data: bytes | bytearray) -> Iterator[tuple[int, int]]:
    """Bornes ``(début, fin)`` des NAL d'un flux annexe B, séparées aux codes de début, zéros de fin retirés, NAL vides
    écartées, produites au fil du balayage. Codes de début cherchés par numpy, par blocs (GIL libéré, mémoire de
    travail bornée quel que soit le PES) ; deux codes ``00 00 01`` ne se chevauchent jamais, la recherche vectorielle
    trouve donc ceux de ``bytes.find``."""
    array = np.frombuffer(data, dtype=np.uint8)
    previous = -1

    def span(start: int, end: int) -> tuple[int, int] | None:
        while end > start and data[end - 1] == 0:
            end -= 1
        return (start, end) if end > start else None

    for offset in range(0, max(0, array.size - 2), _SCAN_BYTES):
        part = array[offset:offset + _SCAN_BYTES + 2]
        candidates = np.flatnonzero(part[2:] == 1)
        if not candidates.size:
            continue
        candidates = candidates[(part[candidates] == 0) & (part[candidates + 1] == 0)]
        for start in (candidates + (offset + 3)).tolist():
            if previous >= 0 and (found := span(previous, start - 3)) is not None:
                yield found
            previous = start
    if previous >= 0 and (found := span(previous, len(data))) is not None:
        yield found


def annexb_nal_spans(data: bytes | bytearray) -> list[tuple[int, int]]:
    """Liste des bornes de :func:`iter_annexb_nal_spans`."""
    return list(iter_annexb_nal_spans(data))


def annexb_nals(data: bytes) -> Iterator[bytes]:
    """NAL d'un flux annexe B, séparées aux codes de début, zéros de fin retirés."""
    for start, end in iter_annexb_nal_spans(data):
        yield data[start:end]


def stream_digest() -> Any:
    """Empreinte d'un flux pour l'écriture confirmée (relevé et blocs écrits) : SHA-1, contrôle d'intégrité de nos
    propres octets sans enjeu cryptographique ; 2,9 Go/s avec les instructions SHA du processeur, jamais moins que
    BLAKE2b sans elles (la lecture du disque en était limitée)."""
    return hashlib.sha1(usedforsecurity=False)


def update_nal_digest(digest: Any, nal: bytes) -> None:
    """Représentation commune des NAL : longueur sur 4 octets puis NAL (comme un MKV à préfixes de 4)."""
    digest.update(len(nal).to_bytes(4, "big"))
    digest.update(nal)


def _hash_parts(digest: Any, parts: tuple) -> None:
    """Hache les morceaux d'un élément ; aucune référence ne survit au retour."""
    for part in parts:
        digest.update(part)


class _Hasher:
    """Fil des empreintes : SHA-1 libère le GIL, le relevé découpe les PES suivants pendant le hachage (un quart de son
    temps sur un film). Une seule file : chaque empreinte reçoit ses morceaux dans l'ordre. File bornée en octets
    (travail en cours compris). Démarré au premier morceau, arrêté par :meth:`stop` ; une erreur de hachage lève
    ``failed`` aussitôt (le relais arrête alors les processus) et est rendue au morceau suivant, à la lecture d'une
    empreinte ou à l'arrêt."""

    def __init__(self, failed: threading.Event) -> None:
        self.failed = failed
        self._items: deque[tuple[Any, tuple, int]] = deque()
        self._condition = threading.Condition()
        self._queued = 0
        self._closing = False
        self._discard = False
        self._thread: threading.Thread | None = None
        self._failure: BaseException | None = None

    def submit(self, digest: Any, parts: tuple, size: int) -> None:
        size += _HASH_PART_OVERHEAD  # élément de file compté, même pour une charge minuscule
        with self._condition:
            while (self._queued and self._queued + size > _HASH_QUEUE_BYTES and self._failure is None
                   and not self._discard):
                self._condition.wait()
            if self._failure is not None:
                self._raise_failure()
            if self._discard:
                return
            if self._thread is None:
                thread = threading.Thread(target=self._run, name="bluray-survey-digest", daemon=True)
                thread.start()  # refus du système : rien n'est retenu, l'erreur remonte telle quelle
                self._thread = thread
            self._items.append((digest, parts, size))
            self._queued += size
            self._condition.notify_all()

    def _run(self) -> None:
        while True:
            with self._condition:
                while not self._items and not self._closing:
                    self._condition.wait()
                if not self._items:
                    return
                item: tuple[Any, tuple, int] | None = self._items.popleft()
                skip = self._failure is not None or self._discard
            assert item is not None
            size = item[2]
            try:
                if not skip:
                    _hash_parts(item[0], item[1])
            except BaseException as exc:  # noqa: BLE001 — rendue au fil du relevé, sans la pile (qui garderait le PES)
                with self._condition:
                    self._failure = self._failure or exc.with_traceback(None)
                self.failed.set()
            finally:
                # Élément lâché avant de rendre le budget : une vue retiendrait tout le PES jusqu'au morceau suivant.
                item = None
                with self._condition:
                    self._queued -= size
                    self._condition.notify_all()

    def _raise_failure(self) -> NoReturn:
        """Lève une copie de l'erreur de hachage (même type, même message) : l'originale, gardée sans pile, ne se
        voit jamais rattacher les cadres de l'appelant, qui retiendraient le PES en cours."""
        failure = self._failure
        assert failure is not None
        try:
            copied = copy.copy(failure)
        except Exception:  # noqa: BLE001 — exception non copiable : message conservé
            copied = RuntimeError(str(failure))
        raise copied from None

    def drain(self) -> None:
        """Attend que tous les morceaux remis soient hachés (lecture d'une empreinte)."""
        with self._condition:
            while self._queued and self._failure is None:
                self._condition.wait()
            if self._failure is not None:
                self._raise_failure()

    def abandon(self) -> None:
        """Relevé abandonné (annulation, échec) : morceaux en attente écartés, empreintes inutilisables."""
        with self._condition:
            self._discard = True
            while self._items:
                self._queued -= self._items.popleft()[2]
            self._condition.notify_all()

    def stop(self) -> None:
        with self._condition:
            self._closing = True
            self._condition.notify_all()
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        if self._failure is not None:
            self._raise_failure()


class DiskArray:
    """Tableau structuré lu sur disque par fenêtres (``np.fromfile``, fichier rouvert à chaque lecture) : aucune
    projection ni descripteur gardé, mémoire bornée, fichiers supprimables à tout moment (Windows compris).

    Tranches contiguës et rangs rendent des tableaux en mémoire ; un nom de champ rend la colonne entière (réservé
    aux petits relevés : couches vidéo, PGS) ; :meth:`windows` parcourt le reste."""

    def __init__(self, path: Path, dtype: np.dtype) -> None:
        self.path = path
        self.dtype = np.dtype(dtype)
        size = path.stat().st_size if path.exists() else 0
        if size % self.dtype.itemsize:
            raise OSError(f"relevé {path.name} tronqué")
        self._length = size // self.dtype.itemsize

    def __len__(self) -> int:
        return self._length

    @property
    def size(self) -> int:
        return self._length

    def _read(self, start: int, stop: int) -> np.ndarray:
        count = max(0, min(stop, self._length) - start)
        if not count:
            return np.zeros(0, dtype=self.dtype)
        rows = np.fromfile(self.path, dtype=self.dtype, count=count, offset=start * self.dtype.itemsize)
        if len(rows) != count:
            raise OSError(f"relevé {self.path.name} lu partiellement")
        return rows

    def __getitem__(self, key: object) -> np.ndarray:
        if isinstance(key, str):
            return self.column(key)
        if isinstance(key, slice):
            start, stop, step = key.indices(self._length)
            if step != 1:
                raise ValueError("pas de tranche non contigu")
            return self._read(start, stop)
        if isinstance(key, (int, np.integer)):
            index = int(key) + (self._length if int(key) < 0 else 0)
            if not 0 <= index < self._length:
                raise IndexError(index)
            return self._read(index, index + 1)[0]
        raise TypeError(f"indice non pris en charge : {type(key).__name__}")

    def windows(self, size: int = 1 << 20) -> Iterator[tuple[int, np.ndarray]]:
        for start in range(0, self._length, size):
            yield start, self._read(start, start + size)

    def column(self, name: str) -> np.ndarray:
        parts = [window[name].copy() for _start, window in self.windows()]
        return np.concatenate(parts) if parts else np.zeros(0, dtype=self.dtype[name])

    def column_sum(self, name: str) -> int:
        return sum(int(window[name].astype(np.int64).sum()) for _start, window in self.windows())


@dataclass
class PidSurvey:
    """Relevé d'un PID : enregistrements PES sur disque, empreintes, défauts de transport."""

    pid: int
    records_path: Path
    kind: str
    keep_payloads: bool
    count: int = 0
    digests: dict[int, Any] = field(default_factory=dict)
    #: Ruptures de continuité : (paquet, paquet livré précédent du PID, compteur attendu, compteur reçu).
    breaks: list[tuple[int, int, int, int]] = field(default_factory=list)
    breaks_overflow: bool = False
    transport_errors: list[int] = field(default_factory=list)
    malformed: list[tuple[int, str]] = field(default_factory=list)
    last_cc: int | None = None
    last_spn: int = -1
    #: Plus grand PTS livré (borne de temps du sondage).
    last_pts: int = -1
    #: Premier PES utile livré de chaque flux du PID (groupe → (paquet, PTS)) ; PGS : premier PCS (dimensions).
    firsts: dict[int, tuple[int, int]] = field(default_factory=dict)
    _pending: list[tuple] = field(default_factory=list)
    _buffer: bytearray = field(default_factory=bytearray)
    _spn: int = -1
    _handle: BinaryIO | None = None
    _payloads: BinaryIO | None = None
    _units: BinaryIO | None = None
    _split: dict[int, SplitState] = field(default_factory=dict)
    #: Attente des morceaux encore à hacher (fil des empreintes du relevé).
    _drain: Callable[[], None] | None = None

    @property
    def video(self) -> bool:
        return self.kind == "video"

    @property
    def first(self) -> tuple[int, int] | None:
        return min(self.firsts.values()) if self.firsts else None

    def records(self) -> DiskArray:
        """Enregistrements PES (ordre du fichier), lus depuis le disque par fenêtres."""
        return DiskArray(self.records_path, RECORD)

    def digest(self, group: int = 0) -> str:
        if self._drain is not None:
            self._drain()
        found = self.digests.get(group)
        return found.hexdigest() if found is not None else stream_digest().hexdigest()

    @property
    def units_path(self) -> Path:
        return self.records_path.with_name(f"units-{self.pid:04x}.bin")


def _close(handle: BinaryIO | None) -> BaseException | None:
    """Ferme un fichier du relevé ; rend l'erreur (disque plein) sans empêcher la fermeture des suivants."""
    if handle is None:
        return None
    try:
        handle.close()
    except OSError as exc:
        return exc
    return None


def _payload_bytes(header: np.ndarray, offset: np.ndarray) -> bytes:
    """Charges des paquets bout à bout : colonnes 8 et suivantes par tranches contiguës, seuls les paquets à champ
    d'adaptation (rares : début de PES, bourrage) découpés à leur propre décalage. Corps rendu contigu d'abord : sur
    une tranche non contiguë, ``tobytes`` de numpy < 2 copie octet par octet (dix fois plus lent)."""
    body = np.ascontiguousarray(header[:, 8:])
    special = np.flatnonzero(offset != 8).tolist()
    if not special:
        return body.tobytes()
    pieces, previous = [], 0
    for row in special:
        pieces.append(body[previous:row].tobytes())
        pieces.append(header[row, int(offset[row]):].tobytes())
        previous = row + 1
    pieces.append(body[previous:].tobytes())
    return b"".join(pieces)


class StreamSurvey:
    """Relevé incrémental : :meth:`feed` reçoit les fenêtres livrées dans l'ordre, :meth:`close` termine."""

    def __init__(self, work_dir: Path, pids: dict[int, str], *, payload_pids: set[int] | None = None,
                 groups: dict[int, dict[int, int]] | None = None, lpcm_pids: set[int] | None = None,
                 lpcm_bounds: tuple[int, int] | None = None,
                 codecs: dict[int, dict[int, str]] | None = None, filter_pids: frozenset[int] = frozenset()
                 ) -> None:
        """``pids`` : PID → nature (``video`` : empreinte sur les NAL normalisées, PTS exigé ; ``audio`` : PTS
        exigé, unités relevées ; ``pgs`` : PTS exigé sur le PCS ; autre : charge seule). ``groups`` : PID →
        extension d'identifiant de flux → flux démultiplexé (un PID TrueHD + AC-3 donne deux flux). ``codecs`` :
        PID → flux → codec (découpage audio). ``payload_pids`` : PID dont les PES sont conservés en entier
        (référence PGS). ``filter_pids`` : PID du filtre de libbluray, dont les débuts de PES livrés sont consignés.
        """
        from core.bluray_p7.lpcm import LpcmReference

        self.work_dir = work_dir
        self.groups = groups or {}
        self.codecs = codecs or {}
        #: Référence LPCM décodée indépendamment (D8), par PID converti en FLAC.
        self.lpcm = {pid: LpcmReference(bounds=lpcm_bounds) for pid in (lpcm_pids or set())}
        keep = payload_pids or set()
        self.pids = {
            pid: PidSurvey(pid, work_dir / f"survey-{pid:04x}.bin", kind, pid in keep)
            for pid, kind in pids.items()
        }
        #: Levé dès qu'une empreinte ne peut être calculée (fil des empreintes) : arrêt de la lecture sans attendre.
        self.failed = threading.Event()
        self._hasher = _Hasher(self.failed)
        for survey in self.pids.values():
            survey._drain = self._hasher.drain
        self._pid_array = np.array(sorted(pids), dtype=np.int32)
        self._filter_array = np.array(sorted(filter_pids), dtype=np.int32)
        self.pusi_path = work_dir / "pusi.bin"
        self._pusi: BinaryIO | None = None
        self.pusi_count = 0
        self.packets = 0
        self.encrypted_units: list[int] = []
        self.sync_losses: list[int] = []
        self.null_count = 0
        self._nulls: BinaryIO | None = None
        self.head = b""
        self._tail: list[bytes | bytearray] = []
        self._closed = False

    # -- alimentation -------------------------------------------------------------------------------------
    def feed(self, raw: bytes | bytearray) -> None:
        if len(raw) % M2TS_PACKET:
            raise ValueError("fenêtre non alignée sur les paquets")
        count = len(raw) // M2TS_PACKET
        if not count:
            return
        if not self.head:
            self.head = bytes(raw[:WINDOW])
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
            if self._nulls is None:
                self._nulls = (self.work_dir / "nulls.bin").open("wb")
            (base + nulls).astype("<u8").tofile(self._nulls)
        if self._filter_array.size:
            starts = np.flatnonzero(((array[:, 5] & 0x40) != 0) & np.isin(pid, self._filter_array))
            if starts.size:
                pts, flags = libbluray_pts(array[starts])
                log = np.zeros(starts.size, dtype=PUSI)
                log["spn"], log["pid"], log["pts"], log["flags"] = base + starts, pid[starts], pts, flags
                if self._pusi is None:
                    self._pusi = self.pusi_path.open("wb")
                log.tofile(self._pusi)
                self.pusi_count += int(starts.size)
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
        length = header[:, 8].astype(np.int16)
        offset = np.where(adaptation, 9 + length, 8).astype(np.int16)
        bad_adaptation = (control == 0) | (adaptation & has_payload & (length > 182)) \
            | (adaptation & ~has_payload & (length != 183))
        if bad_adaptation.any():
            survey.malformed.append((int(base + rows[np.flatnonzero(bad_adaptation)[0]]), "champ d'adaptation invalide"))
        keep = has_payload & ~bad_adaptation
        cc = (header[:, 7] & 0x0F).astype(np.int16)[keep]
        kept_rows = rows[keep]
        if cc.size:
            previous_cc = np.concatenate(([survey.last_cc if survey.last_cc is not None else -1], cc[:-1]))
            previous_spn = np.concatenate(([survey.last_spn], base + kept_rows[:-1]))
            expected = (previous_cc + 1) % 16
            breaks = np.flatnonzero((previous_cc >= 0) & (cc != expected))
            if breaks.size:
                for rank in breaks.tolist():
                    if len(survey.breaks) >= MAX_BREAKS:
                        survey.breaks_overflow = True
                        break
                    survey.breaks.append((int(base + kept_rows[rank]), int(previous_spn[rank]), int(expected[rank]),
                                          int(cc[rank])))
            survey.last_cc = int(cc[-1])
            survey.last_spn = int(base + kept_rows[-1])
        rows, header, offset = kept_rows, header[keep], offset[keep]
        if not rows.size:
            return
        payload = _payload_bytes(header, offset)
        lengths = (M2TS_PACKET - offset).astype(np.int64)
        starts = np.concatenate(([0], np.cumsum(lengths)[:-1]))
        unit_start = (header[:, 5] & 0x40) != 0
        previous = 0
        for position, row in zip(starts[unit_start].tolist(), rows[unit_start].tolist()):
            if survey._spn >= 0:
                self._append(survey, payload[previous:position])
            self._finish(survey)
            survey._spn = base + row
            previous = position
        if survey._spn >= 0:
            self._append(survey, payload[previous:])

    @staticmethod
    def _append(survey: PidSurvey, data: bytes) -> None:
        """Charge ajoutée au PES en cours ; au-delà de ``MAX_PES_BYTES`` (début suivant absent), PES déclaré
        malformé et abandonné : la mémoire du relevé reste bornée."""
        if survey._spn < 0:
            return
        if len(survey._buffer) + len(data) > MAX_PES_BYTES:
            survey.malformed.append((survey._spn, f"PES de plus de {MAX_PES_BYTES} octets (début suivant absent)"))
            survey._buffer = bytearray()
            survey._spn = -1
            return
        survey._buffer += data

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
        flags = 0
        if survey.kind == "pgs" and payload[:1] == b"\x16":
            flags |= COMPOSITION
        if not defect and pts < 0 and (survey.kind in ("video", "audio") or flags & COMPOSITION):
            defect = "PTS absent"
        if defect:
            flags |= MALFORMED
            if len(survey.malformed) < 64:
                survey.malformed.append((spn, defect))
        # PID partagé (TrueHD + AC-3) : extension hors de la carte du programme → flux écarté (-1), jamais mêlé.
        mapping = self.groups.get(survey.pid)
        group = mapping.get(extension, -1) if mapping else 0
        digest = survey.digests.get(group)
        if digest is None:
            digest = survey.digests[group] = stream_digest()
        csize = len(payload)
        if survey.video:
            csize = 0
            view = memoryview(payload)  # NAL hachées sans copie
            parts: list[bytes | memoryview] = []
            size = 0
            for start, end in iter_annexb_nal_spans(payload):
                parts += ((end - start).to_bytes(4, "big"), view[start:end])
                size += 4 + end - start
                if len(parts) >= _HASH_BATCH_PARTS or size >= _HASH_BATCH_BYTES:
                    self._submit_parts(digest, parts, size, len(payload))
                    csize += size
                    parts, size = [], 0
            if parts:
                self._submit_parts(digest, parts, size, len(payload))
                csize += size
        elif payload:
            self._hasher.submit(digest, (payload,), len(payload))
        units, samples, rate = 0, 0, 0
        codec = self.codecs.get(survey.pid, {}).get(group)
        if survey.kind == "audio" and codec and not defect:
            found = split_units(codec, payload, survey._split.setdefault(group, SplitState()))
            if found is not None:
                pieces, rate = found
                units, samples = len(pieces), sum(piece[1] for piece in pieces)
                if units > 1:
                    if survey._units is None:
                        survey._units = survey.units_path.open("wb")
                    survey._units.write(struct.pack("<QI", survey.count, units))
                    survey._units.write(np.array([piece[0] for piece in pieces], dtype="<u4").tobytes())
                    survey._units.write(np.array([piece[1] for piece in pieces], dtype="<u4").tobytes())
        reference = self.lpcm.get(survey.pid)
        if reference is not None and not defect:
            reference.feed_pes(payload, pts)
        useful = pts >= 0 and not defect and (survey.kind != "pgs" or flags & COMPOSITION)
        if useful and group not in survey.firsts:
            survey.firsts[group] = (spn, pts)
        if pts >= 0 and not defect:
            survey.last_pts = max(survey.last_pts, pts)
        # adler32 initialisé à 0, comme framecrc (repère de localisation seulement, l'empreinte forte tranche).
        survey._pending.append((spn, pts, dts, len(payload), zlib.adler32(payload, 0), flags, extension, csize,
                                units, samples, rate))
        if survey.keep_payloads:
            if survey._payloads is None:
                survey._payloads = (self.work_dir / f"pes-{survey.pid:04x}.bin").open("wb")
            survey._payloads.write(struct.pack("<QqqI", spn, pts, dts, len(payload)) + payload)
        survey.count += 1
        if len(survey._pending) >= 4096:
            self._flush(survey)

    def _submit_parts(self, digest: Any, parts: list[bytes | memoryview], size: int, source_size: int) -> None:
        """Remet un lot au fil des empreintes, le budget de la file comptant ce qui reste en mémoire. Vues gardées (sans
        copie) pour quelques NAL couvrant au moins la moitié du PES : elles retiennent tout le PES, compté en entier.
        Sinon (nombreuses petites NAL, lot minoritaire d'un grand PES) le lot est réuni en un tampon à sa taille."""
        if len(parts) > _HASH_JOIN_PARTS or 2 * size < source_size:
            joined = b"".join(parts)
            self._hasher.submit(digest, (joined,), len(joined))
        else:
            self._hasher.submit(digest, tuple(parts), source_size + _HASH_PART_OVERHEAD * len(parts))

    @staticmethod
    def _flush(survey: PidSurvey) -> None:
        if not survey._pending:
            return
        if survey._handle is None:
            survey._handle = survey.records_path.open("wb")
        np.array(survey._pending, dtype=RECORD).tofile(survey._handle)
        survey._pending.clear()

    def abandon(self) -> None:
        """Lecture abandonnée : le hachage en attente est écarté (fermeture immédiate, empreintes inutilisables)."""
        self._hasher.abandon()

    def close(self) -> None:
        """Termine les PES en cours et ferme les fichiers du relevé."""
        if self._closed:
            return
        self._closed = True
        failure: BaseException | None = None
        for survey in self.pids.values():
            try:
                self._finish(survey)
                self._flush(survey)
            except BaseException as exc:  # noqa: BLE001 — fichiers fermés quoi qu'il arrive, erreur rendue ensuite
                failure = failure or exc
            for handle in (survey._handle, survey._payloads, survey._units):
                failure = _close(handle) or failure
        failure = _close(self._pusi) or failure
        failure = _close(self._nulls) or failure
        try:
            self._hasher.stop()
        except BaseException as exc:  # noqa: BLE001
            failure = failure or exc
        if failure is not None:
            raise failure

    # -- résultats ----------------------------------------------------------------------------------------
    @property
    def delivered_bytes(self) -> int:
        return self.packets * M2TS_PACKET

    @property
    def tail(self) -> bytes:
        joined = b"".join(self._tail)
        return joined[-WINDOW:]

    def null_positions(self) -> DiskArray:
        """Rangs (paquets) des paquets livrés en 0x1FFF, dans l'ordre, lus depuis le disque par fenêtres."""
        return DiskArray(self.work_dir / "nulls.bin", np.dtype("<u8"))

    def pusi_log(self) -> DiskArray:
        """Débuts de PES livrés des PID du filtre (ordre du clip), lus depuis le disque par fenêtres."""
        return DiskArray(self.pusi_path, PUSI)


def iter_units(path: Path) -> Iterator[tuple[int, np.ndarray, np.ndarray]]:
    """PES découpés en plusieurs unités audio : (rang du PES, tailles, échantillons), dans l'ordre."""
    if not path.exists():
        return
    with path.open("rb") as handle:
        while head := handle.read(12):
            rank, count = struct.unpack("<QI", head)
            sizes = np.frombuffer(_exactly(handle, 4 * count), dtype="<u4")
            samples = np.frombuffer(_exactly(handle, 4 * count), dtype="<u4")
            yield rank, sizes, samples


def _exactly(handle: BinaryIO, size: int) -> bytes:
    data = handle.read(size)
    if len(data) != size:
        raise OSError("relevé tronqué")
    return data


def iter_pes_payloads(path: Path) -> Iterator[tuple[int, int, int, bytes]]:
    """PES conservés d'un PID (référence PGS) : (paquet, PTS, DTS, charge) dans l'ordre du fichier."""
    with path.open("rb") as handle:
        while head := handle.read(28):
            spn, pts, dts, size = struct.unpack("<QqqI", head)
            yield spn, pts, dts, _exactly(handle, size)


def write_pes_payloads(path: Path, entries: Iterable[tuple[int, int, int, bytes]]) -> None:
    """Écrit des PES au format de :func:`iter_pes_payloads` ; un générateur source est fermé même si l'écriture
    échoue (disque plein), pour que son fichier reste supprimable."""
    try:
        with path.open("wb") as handle:
            for spn, pts, dts, payload in entries:
                handle.write(struct.pack("<QqqI", spn, pts, dts, len(payload)) + payload)
    finally:
        close = getattr(entries, "close", None)
        if close is not None:
            close()
