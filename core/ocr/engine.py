"""Moteur OCR des sous-titres image : protocole commun (lots de lignes en niveaux de gris), erreurs typées, session
(moteur chargé une fois, libéré à la fin), moteur simulé pour les tests. Le moteur réel vient d'une extension."""
from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol

import numpy as np

#: Lignes par appel au plus ; largeur maximale d'une ligne (px).
MAX_BATCH = 64
MAX_WIDTH = 4096
NOT_INSTALLED = "OCR non installé"


class OcrError(Exception):
    """Échec de l'OCR."""


class OcrUnavailable(OcrError):
    """Moteur absent ou inutilisable : ``reason`` dit pourquoi (appariement par image à la place)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class OcrInputError(OcrError):
    """Lot refusé : trop de lignes, ligne vide, hauteur ou largeur hors contrat, type d'image."""


@dataclass(frozen=True)
class OcrLine:
    """Texte reconnu d'une ligne, confiance (0–1) et confiance de chaque caractère."""

    text: str
    confidence: float
    char_confidences: tuple[float, ...] = ()


class OcrEngine(Protocol):
    """Moteur : ``name``, prétraitement attendu (hauteur des lignes, largeur minimale, marge droite) et modèle par
    langue (clé :func:`core.lang_tags.language_key` : « fra », « eng »… ; absente : langue non reconnue)."""

    name: str
    line_height: int
    min_width: int
    right_margin: int

    def model(self, language: str) -> str | None: ...

    def recognize(self, lines: Sequence[np.ndarray], language: str) -> list[OcrLine]: ...

    def close(self) -> None: ...


def check_batch(engine: OcrEngine, lines: Sequence[np.ndarray]) -> None:
    """Contrat d'un lot : au plus :data:`MAX_BATCH` lignes 8 bits en niveaux de gris, à la hauteur du moteur, de
    largeur 1 à :data:`MAX_WIDTH`."""
    if not 0 < len(lines) <= MAX_BATCH:
        raise OcrInputError(f"lot de {len(lines)} lignes (1 à {MAX_BATCH})")
    for line in lines:
        if line.dtype != np.uint8 or line.ndim != 2:
            raise OcrInputError("ligne attendue en niveaux de gris 8 bits")
        if line.shape[0] != engine.line_height or not 0 < line.shape[1] <= MAX_WIDTH:
            raise OcrInputError(f"ligne de {line.shape[1]} × {line.shape[0]} px (hauteur {engine.line_height}, "
                                f"largeur ≤ {MAX_WIDTH})")


@dataclass
class SimulatedOcrEngine:
    """Moteur simulé (tests) : texte rendu par ``read(ligne)`` (défaut : rien), langues de ``models``, échec forcé par
    ``fail``. Compte les lots reçus et sa fermeture."""

    read: Callable[[np.ndarray], OcrLine] = lambda _line: OcrLine("", 0.0)
    models: Mapping[str, str] = field(default_factory=lambda: {"fra": "latin-sim", "eng": "latin-sim"})
    name: str = "simulé"
    line_height: int = 48
    min_width: int = 320
    right_margin: int = 32
    fail: str = ""
    batches: list[int] = field(default_factory=list)
    closed: bool = False

    def model(self, language: str) -> str | None:
        return self.models.get(language)

    def recognize(self, lines: Sequence[np.ndarray], language: str) -> list[OcrLine]:
        check_batch(self, lines)
        if self.fail:
            raise OcrError(self.fail)
        self.batches.append(len(lines))
        return [self.read(line) for line in lines]

    def close(self) -> None:
        self.closed = True


#: Fabrique du moteur réel (extension) : rend le moteur, ou lève :class:`OcrUnavailable`. Remplacée par l'extension
#: installée ; sans elle, l'OCR est indisponible.
EngineFactory = Callable[[], OcrEngine]


def _missing() -> OcrEngine:
    raise OcrUnavailable(NOT_INSTALLED)


def _installed() -> OcrEngine:
    from .native import NativeOcrEngine

    return NativeOcrEngine.installed()


def installed_engine_factory() -> EngineFactory:
    """Fabrique du moteur de l'extension mvo-ocr installée (chargé à la première demande de la session) ; sans elle :
    indisponible (« OCR non installé »)."""
    return _installed


def ocr_session(mode: str, *, enabled: bool = True, factory: EngineFactory | None = None) -> OcrSession | None:
    """Session d'une opération : ``off`` → aucune (images par empreinte) ; ``auto`` → session, inactive si le réglage
    ``[plugins] ocr_enabled`` est faux (signalé à la lecture des images)."""
    if mode == "off":
        return None
    return OcrSession(factory or installed_engine_factory(), enabled=enabled)


class OcrSession:
    """Moteur chargé une fois à la première demande, partagé par les lectures d'une session (studio, job), libéré
    par :meth:`close`. ``enabled`` faux : OCR désactivé (réglage ou option ``off``). ``use`` : verrou des appels au
    moteur (jamais deux reconnaissances en même temps)."""

    def __init__(self, factory: EngineFactory | None = None, *, enabled: bool = True) -> None:
        self._factory = factory or _missing
        self.enabled = enabled
        self._engine: OcrEngine | None = None
        self._reason = ""
        self._failed = False
        self._closed = False
        self._lock = threading.Lock()
        self.use = threading.Lock()

    def engine(self) -> OcrEngine:
        """Moteur de la session ; :class:`OcrUnavailable` (motif mémorisé) s'il ne peut être chargé."""
        if not self.enabled:
            raise OcrUnavailable("OCR désactivé")
        with self._lock:
            if self._closed:
                raise OcrUnavailable("OCR fermé")  # jamais de moteur rechargé après la fin de la session
            if self._engine is None and not self._failed:
                try:
                    self._engine = self._factory()
                except OcrUnavailable as exc:
                    self._failed, self._reason = True, exc.reason
                except OcrError as exc:
                    self._failed, self._reason = True, str(exc) or "moteur OCR inutilisable"
            if self._engine is None:
                raise OcrUnavailable(self._reason)
            return self._engine

    def close(self) -> None:
        """Moteur libéré (après la reconnaissance en cours) ; la session ne le recharge plus."""
        with self.use, self._lock:
            self._closed = True
            engine, self._engine = self._engine, None
        if engine is not None:
            engine.close()

    def __enter__(self) -> OcrSession:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


__all__ = ["MAX_BATCH", "MAX_WIDTH", "NOT_INSTALLED", "EngineFactory", "OcrEngine", "OcrError", "OcrInputError",
           "OcrLine", "OcrSession", "OcrUnavailable", "SimulatedOcrEngine", "check_batch", "installed_engine_factory",
           "ocr_session"]
