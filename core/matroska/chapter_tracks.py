"""
core/matroska/chapter_tracks.py — Chapitres copiés d'une source : ``ChapterTrack`` remappé vers les pistes de sortie.

Un chapitre peut viser des pistes (``ChapterTrack`` → ``ChapterTrackUID``) ; copié tel quel, il viserait des UID
qui n'existent plus dans la sortie. Chaque UID source est remplacé par les UID de sortie de la piste (plusieurs
pour une piste dupliquée) ; un chapitre dont **toutes** les pistes ciblées sont absentes de la sortie est retiré
(décision DF : le garder sans ``ChapterTrack`` élargirait sa portée à toutes les pistes), chapitres imbriqués
compris. Une édition vidée est retirée, ``Chapters`` vidé aussi. Les CRC-32 des masters réassemblés (``Chapters``,
éditions, chapitres) sont écartés comme dans le writer : recopiés, ils deviendraient invalides (élément facultatif).
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping, Sequence

from .ebml import element, uint_element
from .ids import CRC32_ID
from .reader import payload_children

CHAPTERS_ID = bytes.fromhex("1043a770")
EDITION_ENTRY_ID = bytes.fromhex("45b9")
CHAPTER_ATOM_ID = bytes.fromhex("b6")
CHAPTER_TRACK_ID = bytes.fromhex("8f")
CHAPTER_TRACK_UID_ID = bytes.fromhex("89")
CHAPTER_TIME_IDS = (bytes.fromhex("91"), bytes.fromhex("92"))  # ChapterTimeStart, ChapterTimeEnd (ns)
CHAPTER_SEGMENT_UUID_ID = bytes.fromhex("6e67")  # chapitre lié : bornes dans l'horloge d'un autre segment


def _atom_time(payload: bytes, time_id: bytes) -> int | None:
    """``ChapterTimeStart`` / ``ChapterTimeEnd`` d'un chapitre (ns), ``None`` si absent."""
    return next((int.from_bytes(value, "big") for element_id, value in payload_children(payload)
                 if element_id == time_id), None)


def _remap_atom(payload: bytes, uid_map: Mapping[int, Sequence[int]], shift_ns: int = 0,
                implicit_end_ns: int | None = None) -> tuple[bytes | None, int]:
    """Chapitre réécrit (``None`` : retiré) et nombre de chapitres retirés faute de piste ciblée (lui-même et ses
    enfants compris) ; ``shift_ns`` : début et fin translatés (jamais sous zéro). Chapitre fini avant le départ de la
    sortie (fin, ou pour un chapitre sans enfant ni fin propre début du chapitre suivant ``implicit_end_ns``, passée
    sous zéro) et sans enfant encore lisible : retiré sans être compté, comme FFmpeg écarte un chapitre antérieur au
    départ de son entrée (dans une édition ordonnée, les bornes de lecture sont portées par les enfants)."""
    end_ns = _atom_time(payload, CHAPTER_TIME_IDS[1])
    nested = any(element_id == CHAPTER_ATOM_ID for element_id, _value in payload_children(payload))
    if end_ns is None and not nested:
        end_ns = implicit_end_ns
    expired = shift_ns < 0 and end_ns is not None and end_ns + shift_ns < 0
    following = _following_starts(payload) if shift_ns < 0 else {}
    parts: list[bytes] = []
    removed = 0
    kept_children = 0
    for element_id, value in payload_children(payload):
        if element_id == CRC32_ID:
            continue  # master réassemblé : CRC recopié invalide
        if element_id == CHAPTER_TRACK_ID:
            targets: list[int] = []
            for child_id, child_value in payload_children(value):
                if child_id == CHAPTER_TRACK_UID_ID:
                    targets.extend(uid_map.get(int.from_bytes(child_value, "big"), ()))
            if not targets:
                # Toutes les pistes ciblées absentes : chapitre retiré avec ses enfants (décision DF).
                return None, 1 + _count_atoms(payload)
            parts.append(element(CHAPTER_TRACK_ID, b"".join(uint_element(CHAPTER_TRACK_UID_ID, uid)
                                                             for uid in dict.fromkeys(targets))))
        elif element_id in CHAPTER_TIME_IDS and shift_ns:
            parts.append(uint_element(element_id, max(0, int.from_bytes(value, "big") + shift_ns)))
        elif element_id == CHAPTER_ATOM_ID:
            child, count = _remap_atom(value, uid_map, shift_ns, following.get(value))
            removed += count
            if child is not None:
                parts.append(child)
                kept_children += 1
        else:
            parts.append(element(element_id, value))
    if expired and not kept_children:
        return None, removed
    return element(CHAPTER_ATOM_ID, b"".join(parts)), removed


def _following_starts(payload: bytes) -> dict[bytes, int]:
    """Chapitres enfants d'un chapitre ou d'une édition → début du chapitre suivant du même niveau (fin implicite d'un
    chapitre sans ChapterTimeEnd, comme FFmpeg la complète)."""
    children = [value for element_id, value in payload_children(payload) if element_id == CHAPTER_ATOM_ID]
    starts = sorted(start for value in children if (start := _atom_time(value, CHAPTER_TIME_IDS[0])) is not None)
    result: dict[bytes, int] = {}
    for value in children:
        start = _atom_time(value, CHAPTER_TIME_IDS[0])
        rank = bisect_right(starts, start) if start is not None else len(starts)
        if rank < len(starts):
            result[value] = starts[rank]
    return result


def _links_segments(payload: bytes) -> bool:
    """Un chapitre (à toute profondeur) vise un autre segment (``ChapterSegmentUUID``)."""
    return any(element_id == CHAPTER_SEGMENT_UUID_ID
               or (element_id == CHAPTER_ATOM_ID and _links_segments(value))
               for element_id, value in payload_children(payload))


def _count_atoms(payload: bytes) -> int:
    """Chapitres imbriqués d'un chapitre (récursif)."""
    return sum(1 + _count_atoms(value) for element_id, value in payload_children(payload)
               if element_id == CHAPTER_ATOM_ID)


def remap_chapter_tracks(chapters_payload: bytes, uid_map: Mapping[int, Sequence[int]],
                         shift_ns: int = 0) -> tuple[bytes, int]:
    """Élément ``Chapters`` complet (charge utile ``chapters_payload``) réécrit pour la sortie : ``ChapterTrackUID``
    remappés par ``uid_map`` (UID source → UID de sortie), chapitres sans cible retirés. Renvoie (élément, ``b""`` si
    plus aucun chapitre ; nombre de chapitres retirés)."""
    editions: list[bytes] = []
    removed = 0
    for element_id, value in payload_children(chapters_payload):
        if element_id == CRC32_ID:
            continue
        if element_id != EDITION_ENTRY_ID:
            editions.append(element(element_id, value))
            continue
        parts: list[bytes] = []
        atoms = 0
        # Édition liée à d'autres segments (RFC 9559 § 17.2.1) : bornes dans l'horloge de chaque segment, et
        # chapitres imbriqués contraints par leur parent → édition laissée telle quelle.
        edition_shift = 0 if _links_segments(value) else shift_ns
        following = _following_starts(value) if edition_shift < 0 else {}
        for edition_id, edition_value in payload_children(value):
            if edition_id == CRC32_ID:
                continue
            if edition_id == CHAPTER_ATOM_ID:
                atom, count = _remap_atom(edition_value, uid_map, edition_shift, following.get(edition_value))
                removed += count
                if atom is not None:
                    parts.append(atom)
                    atoms += 1
            else:
                parts.append(element(edition_id, edition_value))
        if atoms:
            editions.append(element(EDITION_ENTRY_ID, b"".join(parts)))
    if not any(item.startswith(EDITION_ENTRY_ID) for item in editions):
        return b"", removed
    return element(CHAPTERS_ID, b"".join(editions)), removed


__all__ = ["remap_chapter_tracks"]
