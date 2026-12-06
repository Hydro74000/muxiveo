"""Générateurs synthétiques pour les tests de la lecture unique Blu-ray : PES, paquets M2TS, PGS, CLPI, MPLS."""
from __future__ import annotations


def _timestamp(marker: int, value: int) -> bytes:
    return bytes([
        (marker << 4) | (((value >> 30) & 0x07) << 1) | 1,
        (value >> 22) & 0xFF, (((value >> 15) & 0x7F) << 1) | 1,
        (value >> 7) & 0xFF, ((value & 0x7F) << 1) | 1,
    ])


def pes(payload: bytes, *, pts: int | None = None, dts: int | None = None, stream_id: int = 0xBD,
        extension: int | None = None, declared_length: bool = True) -> bytes:
    """PES avec PTS / DTS et extension d'identifiant de flux facultatifs."""
    flags = 0
    header = b""
    if pts is not None:
        flags |= 0x80
        header += _timestamp(3 if dts is not None else 2, pts)
        if dts is not None:
            flags |= 0x40
            header += _timestamp(1, dts)
    if extension is not None:
        flags |= 0x01
        header += bytes([0x01, 0x81, extension])  # PES_extension_flag_2, longueur 1, extension
    body = bytes([0x80, flags, len(header)]) + header + payload
    length = len(body) if declared_length and len(body) <= 0xFFFF else 0
    return b"\0\0\1" + bytes([stream_id]) + length.to_bytes(2, "big") + body


def packets(pid: int, data: bytes, *, cc: int = 0) -> list[bytearray]:
    """Paquets M2TS (192 octets) d'un PES ; dernier paquet bourré par champ d'adaptation."""
    out = []
    offset = 0
    first = True
    while offset < len(data) or first:
        chunk = data[offset:offset + 184]
        packet = bytearray(192)
        packet[4] = 0x47
        packet[5] = (0x40 if first else 0) | ((pid >> 8) & 0x1F)
        packet[6] = pid & 0xFF
        if len(chunk) == 184:
            packet[7] = 0x10 | (cc & 0x0F)
            packet[8:192] = chunk
        else:
            stuffing = 183 - len(chunk)
            packet[7] = 0x30 | (cc & 0x0F)
            packet[8] = stuffing
            if stuffing:
                packet[9] = 0x00
                packet[10:9 + stuffing] = b"\xff" * (stuffing - 1)
            packet[9 + stuffing:192] = chunk
        out.append(packet)
        offset += len(chunk)
        cc += 1
        first = False
    return out


def stream(pid: int, pes_list: list[bytes]) -> list[bytearray]:
    result: list[bytearray] = []
    cc = 0
    for item in pes_list:
        made = packets(pid, item, cc=cc)
        cc += len(made)
        result.extend(made)
    return result


def null_packet() -> bytearray:
    packet = bytearray(192)
    packet[4:8] = bytes([0x47, 0x1F, 0xFF, 0x10])
    packet[8:] = b"\xff" * 184
    return packet


def join(*groups: list[bytearray]) -> bytes:
    """Paquets entrelacés (un de chaque groupe à tour de rôle), complétés à l'unité alignée par du bourrage."""
    out: list[bytearray] = []
    iterators = [iter(group) for group in groups]
    while iterators:
        for iterator in list(iterators):
            item = next(iterator, None)
            if item is None:
                iterators.remove(iterator)
            else:
                out.append(item)
    while len(out) % 32:
        out.append(null_packet())
    return b"".join(bytes(packet) for packet in out)


def neutralize(data: bytes, ranks: list[int]) -> bytes:
    """PID de ``ranks`` passés à 0x1FFF comme libbluray (autres bits du paquet conservés)."""
    out = bytearray(data)
    for rank in ranks:
        out[rank * 192 + 5] |= 0x1F
        out[rank * 192 + 6] = 0xFF
    return bytes(out)


# -- PGS ----------------------------------------------------------------------------------------------------------
def segment(kind: int, data: bytes = b"") -> bytes:
    return bytes([kind]) + len(data).to_bytes(2, "big") + data


def pcs(objects: list[tuple[int, int, bool, int, int]], *, state: int = 0x80, palette_update: bool = False,
        palette_id: int = 0, number: int = 0) -> bytes:
    """PCS : objets (objet, fenêtre, forcé, x, y)."""
    data = (1920).to_bytes(2, "big") + (1080).to_bytes(2, "big") + bytes([0x10]) + number.to_bytes(2, "big")
    data += bytes([state, 0x80 if palette_update else 0, palette_id, len(objects)])
    for object_id, window, forced, x, y in objects:
        data += object_id.to_bytes(2, "big") + bytes([window, 0x40 if forced else 0]) + x.to_bytes(2, "big") \
            + y.to_bytes(2, "big")
    return segment(0x16, data)


def wds(windows: list[tuple[int, int, int, int, int]]) -> bytes:
    data = bytes([len(windows)])
    for window, x, y, w, h in windows:
        data += bytes([window]) + b"".join(v.to_bytes(2, "big") for v in (x, y, w, h))
    return segment(0x17, data)


def pds(entries: list[tuple[int, int, int, int, int]], *, palette_id: int = 0, version: int = 0) -> bytes:
    return segment(0x14, bytes([palette_id, version]) + b"".join(bytes(entry) for entry in entries))


def rle(rows: list[list[int]]) -> bytes:
    out = bytearray()
    for row in rows:
        position = 0
        while position < len(row):
            color = row[position]
            count = 1
            while position + count < len(row) and row[position + count] == color and count < 16383:
                count += 1
            if color and count == 1:
                out.append(color)
            elif count < 64:
                out += bytes([0, (0x80 if color else 0) | count]) + (bytes([color]) if color else b"")
            else:
                out += bytes([0, (0xC0 if color else 0x40) | (count >> 8), count & 0xFF]) + \
                    (bytes([color]) if color else b"")
            position += count
        out += b"\0\0"
    return bytes(out)


def ods(object_id: int, rows: list[list[int]]) -> bytes:
    data = rle(rows)
    body = object_id.to_bytes(2, "big") + bytes([0, 0xC0]) + (len(data) + 4).to_bytes(3, "big")
    body += len(rows[0]).to_bytes(2, "big") + len(rows).to_bytes(2, "big") + data
    return segment(0x15, body)


def end() -> bytes:
    return segment(0x80)


def subtitle(color: int = 1, *, forced: bool = False, state: int = 0x80, object_id: int = 0) -> list[bytes]:
    """Jeu d'affichage complet : un objet 4 × 2 de couleur ``color``."""
    return [pcs([(object_id, 0, forced, 100, 900)], state=state), wds([(0, 100, 900, 4, 2)]),
            pds([(color, 200, 128, 128, 255)]), ods(object_id, [[color] * 4, [0, color, color, 0]]), end()]


def erase() -> list[bytes]:
    return [pcs([], state=0), wds([(0, 100, 900, 4, 2)]), end()]


# -- CLPI / MPLS ----------------------------------------------------------------------------------------------------
def ep_map(pid: int, points: list[tuple[int, int]]) -> bytes:
    """Bloc CPI (longueur, type EP_map) d'un PID : une entrée grossière par entrée fine (PTS 90 kHz, paquet)."""
    coarse = b"".join(((rank << 14) | ((pts >> 19) & 0x3FFF)).to_bytes(4, "big") + spn.to_bytes(4, "big")
                      for rank, (pts, spn) in enumerate(points))
    fine = b"".join(((((pts >> 9) & 0x7FF) << 17) | (spn & 0x1FFFF)).to_bytes(4, "big") for pts, spn in points)
    table = (4 + len(coarse)).to_bytes(4, "big") + coarse + fine
    header = bytes([0, 1]) + pid.to_bytes(2, "big") + ((len(points) << 18) | len(points)).to_bytes(6, "big") \
        + (2 + 12).to_bytes(4, "big")
    body = bytes([0x00, 0x01]) + header + table
    return len(body).to_bytes(4, "big") + body


def clpi(*, packets_count: int, start: int, end_: int, stc: int = 1, ref_offset: int = 0,
         entry_points: list[tuple[int, int]] | None = None, cpi: bytes | None = None) -> bytes:
    """CLPI complète et cohérente : ClipInfo, SequenceInfo (une ATC), ProgramInfo vide et CPI (EP_map de 0x1011)."""
    clip_info = bytes(12) + packets_count.to_bytes(4, "big")
    clip_info = len(clip_info).to_bytes(4, "big") + clip_info
    sequence = bytes([0, 1]) + bytes(4) + bytes([stc, ref_offset])
    for _ in range(stc):
        sequence += (0x1001).to_bytes(2, "big") + bytes(4) + start.to_bytes(4, "big") + end_.to_bytes(4, "big")
    sequence = len(sequence).to_bytes(4, "big") + sequence
    program = (2).to_bytes(4, "big") + bytes(2)
    if cpi is None:
        cpi = ep_map(0x1011, entry_points if entry_points is not None else [((2 * start) & ~0x1FF, 0)])
    sequence_at = 40 + len(clip_info)
    program_at = sequence_at + len(sequence)
    cpi_at = program_at + len(program)
    header = b"HDMV0300" + b"".join(v.to_bytes(4, "big") for v in (sequence_at, program_at, cpi_at, 0, 0))
    header += bytes(40 - len(header))
    return header + clip_info + sequence + program + cpi


def mpls(*, clip: str = "00001", in_: int, out: int, items: int = 1, angles: bool = False,
         ref_stc: int = 0, stn: tuple[int, int, int, int] = (1, 1, 1, 0)) -> bytes:
    """MPLS d'un ou plusieurs PlayItems ; STN : comptes vidéo, audio, PG, IG (sans entrées de flux)."""
    start = 58
    data = bytearray(start)
    data[:8] = b"MPLS0200"
    data[8:12] = start.to_bytes(4, "big")
    section = bytearray(b"\0\0\0\0\0\0") + items.to_bytes(2, "big") + b"\0\0"
    for _ in range(items):
        item = bytearray(50)
        item[2:7] = clip.encode()
        item[7:11] = b"M2TS"
        item[11:13] = (0x10 if angles else 0x01).to_bytes(2, "big")
        item[13] = ref_stc
        item[14:18] = in_.to_bytes(4, "big")
        item[18:22] = out.to_bytes(4, "big")
        item[34:36] = (14).to_bytes(2, "big")
        item[38:42] = bytes(stn)
        item[0:2] = (len(item) - 2).to_bytes(2, "big")
        section += item
    section[:4] = (len(section) - 4).to_bytes(4, "big")
    data += section
    data[12:16] = len(data).to_bytes(4, "big")
    data += (2).to_bytes(4, "big") + b"\0\0"
    return bytes(data)


def _crc32_mpeg(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if crc & 0x80000000 else (crc << 1) & 0xFFFFFFFF
    return crc


def _section_packet(pid: int, section: bytes) -> bytearray:
    packet = bytearray(192)
    packet[4:8] = bytes([0x47, 0x40 | (pid >> 8), pid & 0xFF, 0x10])
    body = b"\0" + section + _crc32_mpeg(section).to_bytes(4, "big")
    packet[8:8 + len(body)] = body
    packet[8 + len(body):] = b"\xff" * (184 - len(body))
    return packet


def program_tables(streams: list[tuple[int, int]], *, pmt_pid: int = 0x100) -> list[bytearray]:
    """PAT + PMT (registration « HDMV ») annonçant ``streams`` (PID, stream_type ; PGS = 0x90)."""
    pat = bytes([0x00, 0xB0, 13, 0x00, 0x01, 0xC1, 0, 0, 0x00, 0x01, 0xE0 | (pmt_pid >> 8), pmt_pid & 0xFF])
    info = bytes([0x05, 4]) + b"HDMV"
    entries = b"".join(bytes([kind, 0xE0 | (pid >> 8), pid & 0xFF, 0xF0, 0]) for pid, kind in streams)
    body = bytes([0x00, 0x01, 0xC1, 0, 0, 0xE0 | (0x1001 >> 8), 0x1001 & 0xFF, 0xF0, len(info)]) + info + entries
    pmt = bytes([0x02, 0xB0 | ((len(body) + 4) >> 8), (len(body) + 4) & 0xFF]) + body
    return [_section_packet(0, pat), _section_packet(pmt_pid, pmt)]
