"""Correspondance entre un flux vidéo FFprobe et sa piste MediaInfo."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any


def _identifies(track: Mapping[str, Any], stream: Mapping[str, Any]) -> bool:
    """La piste MediaInfo désigne-t-elle ce flux : rang dans le fichier, sinon identifiant (PID d'un TS, piste MP4) ?"""
    index = stream.get("index")
    if index is not None and str(track.get("StreamOrder") or "").strip() == str(index):
        return True
    try:
        return int(str(stream.get("id") or ""), 0) == int(str(track.get("ID") or ""))
    except ValueError:  # identifiant absent ou composé
        return False


def match_video_track(tracks: Sequence[dict[str, Any]], stream: Mapping[str, Any] | None,
                      streams: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any] | None:
    """Piste MediaInfo du flux ; ``streams`` = flux vidéo du fichier, images jointes exclues.

    Jamais celle d'un autre flux : à défaut d'identité commune, le rang ne départage que des listes de même longueur.
    """
    if not tracks:
        return None
    if not stream:
        return tracks[0]
    for track in tracks:
        if _identifies(track, stream):
            return track
    others = [other for other in streams if other.get("index") != stream.get("index")]
    if any(_identifies(track, other) for track in tracks for other in others):
        return None
    if not others:
        return tracks[0] if len(tracks) == 1 else None
    rank = sum(1 for other in others if int(other.get("index") or 0) < int(stream.get("index") or 0))
    return tracks[rank] if len(tracks) == len(others) + 1 else None


def mastering_luminance(track: Mapping[str, Any]) -> tuple[float | None, float | None]:
    """(min, max) en nits de l'écran de mastering : champs séparés, sinon texte seul (MediaInfo 24.01, Ubuntu 24.04)."""
    text = str(track.get("MasteringDisplay_Luminance") or "")

    def read(bound: str) -> float | None:
        value = str(track.get(f"MasteringDisplay_Luminance_{bound.capitalize()}") or "")
        match = re.search(r"\d+(?:\.\d+)?", value) or re.search(rf"(?<={bound}: )\d+(?:\.\d+)?", text)
        return float(match.group(0)) if match else None

    return read("min"), read("max")
