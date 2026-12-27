"""Miniature et insertion des métadonnées simulées : les vidéos de ces tests sont des fichiers factices."""
from __future__ import annotations

from pathlib import Path

from core.matroska.hevc.miniature import Miniature
from core.workflows.encode.runtime import metadata_inject, multi_video, nvencc_execution


class FakeInjectedReader:
    """Lecteur injecté factice ; ``opened`` garde les arguments de chaque ouverture."""

    opened: list[dict] = []

    def __init__(self, encoded_mkv: Path, injected_hevc: Path, **kwargs) -> None:
        self.path, self.injected_hevc = encoded_mkv, injected_hevc
        type(self).opened.append({"encoded_mkv": encoded_mkv, "injected_hevc": injected_hevc, **kwargs})

    def summary(self) -> tuple[str, str | None]:
        return "Métadonnées insérées dans 1 image(s).", None


def install(monkeypatch, *, frames: int = 1) -> type[FakeInjectedReader]:
    """Remplace les trois fonctions dans chaque route d'encodage ; rend la classe du lecteur."""

    def miniature(_encoded, output, **_kwargs) -> Miniature:
        Path(output).parent.mkdir(parents=True, exist_ok=True)
        Path(output).write_bytes(b"\0" * 4096)
        return Miniature(frames, 0)

    def injected(_reader, output) -> None:
        Path(output).write_bytes(b"\0" * 100_000)

    reader = type("FakeInjectedReader", (FakeInjectedReader,), {"opened": []})
    for module in (metadata_inject, multi_video, nvencc_execution):
        monkeypatch.setattr(module, "write_miniature", miniature)
        monkeypatch.setattr(module, "write_injected", injected)
        monkeypatch.setattr(module, "InjectedReader", reader)
    return reader
