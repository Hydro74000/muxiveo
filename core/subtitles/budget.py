"""Budget de décodage des sous-titres image : octets réservés avant toute allocation de pixels.

Chaque tampon (indices de palette, RGBA, temporaires) est réservé **avant** son allocation ; une réservation qui
dépasserait le plafond est refusée (:class:`BudgetExceeded`) sans rien allouer, et toute réservation est rendue à la
sortie de son bloc ``with``, exception comprise. Le budget est injectable (tests, studio) ; le plafond partagé par
processus le remplacera (lot B4).
"""
from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager

#: Plafond d'un budget créé sans valeur explicite (images RGBA d'un studio).
DEFAULT_DECODE_BUDGET_BYTES = 256 * 1024 * 1024


class BudgetExceeded(MemoryError):
    """Réservation refusée : le décodage demandé dépasserait le budget."""


class DecodeBudget:
    """Octets réservés par les décodages en cours, sous un plafond ; sûr entre fils."""

    def __init__(self, limit_bytes: int = DEFAULT_DECODE_BUDGET_BYTES) -> None:
        if limit_bytes < 0:
            raise ValueError("Budget de décodage négatif.")
        self._limit = limit_bytes
        self._used = 0
        self._lock = threading.Lock()

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def used(self) -> int:
        with self._lock:
            return self._used

    @contextmanager
    def reserve(self, size: int) -> Iterator[None]:
        """Réserve ``size`` octets pour la durée du bloc ; :class:`BudgetExceeded` si le plafond serait dépassé."""
        size = max(0, int(size))
        with self._lock:
            if self._used + size > self._limit:
                raise BudgetExceeded(
                    f"décodage refusé : {size} octets demandés, {self._limit - self._used} disponibles")
            self._used += size
        try:
            yield
        finally:
            with self._lock:
                self._used -= size


__all__ = ["BudgetExceeded", "DEFAULT_DECODE_BUDGET_BYTES", "DecodeBudget"]
