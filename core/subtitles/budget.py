"""Budget de décodage des sous-titres image : octets réservés avant toute allocation, sous un plafond.

Réservation refusée sans rien allouer (:class:`BudgetExceeded`) ; ``parent`` : plafond partagé débité en même temps.
"""
from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable, Hashable, Iterable, Iterator
from contextlib import contextmanager
from typing import Generic, TypeVar

#: Plafond d'un budget créé sans valeur explicite (images RGBA d'un studio).
DEFAULT_DECODE_BUDGET_BYTES = 256 * 1024 * 1024
#: Coût forfaitaire d'une entrée de cache (objets Python autour des octets comptés).
CACHE_ENTRY_OVERHEAD = 256


class BudgetExceeded(MemoryError):
    """Réservation refusée : le décodage demandé dépasserait le budget."""


class DecodeBudget:
    """Octets réservés sous un plafond, sûr entre fils ; ``reclaim(octets)`` libère de la place avant un refus."""

    def __init__(self, limit_bytes: int = DEFAULT_DECODE_BUDGET_BYTES, *, parent: DecodeBudget | None = None,
                 reclaim: Callable[[int], None] | None = None) -> None:
        if limit_bytes < 0:
            raise ValueError("Budget de décodage négatif.")
        self._limit = limit_bytes
        self._used = 0
        self._high_water = 0
        self._lock = threading.Lock()
        self._parent = parent
        self._reclaim = reclaim

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def used(self) -> int:
        with self._lock:
            return self._used

    @property
    def high_water(self) -> int:
        """Plus forte occupation atteinte (relevée sous le verrou à chaque débit)."""
        with self._lock:
            return self._high_water

    def _take(self, size: int) -> bool:
        for attempt in range(2):
            with self._lock:
                missing = self._used + size - self._limit
                if missing <= 0:
                    self._used += size
                    self._high_water = max(self._high_water, self._used)
                    break
            if attempt or self._reclaim is None or size > self._limit:
                return False
            self._reclaim(missing)  # hors verrou : la place libérée repasse par release()
        if self._parent is not None and not self._parent._take(size):
            with self._lock:
                self._used -= size
            return False
        return True

    def hold(self, size: int) -> bool:
        """Débite ``size`` octets jusqu'à :meth:`release` ; ``False`` (rien débité) si un plafond serait dépassé."""
        return self._take(max(0, int(size)))

    def release(self, size: int) -> None:
        size = max(0, int(size))
        with self._lock:
            self._used -= size
        if self._parent is not None:
            self._parent.release(size)

    @contextmanager
    def reserve(self, size: int) -> Iterator[None]:
        """Réserve ``size`` octets pour la durée du bloc ; :class:`BudgetExceeded` si un plafond serait dépassé."""
        size = max(0, int(size))
        if not self._take(size):
            raise BudgetExceeded(f"décodage refusé : {size} octets demandés, {self._limit - self.used} disponibles")
        try:
            yield
        finally:
            self.release(size)


#: Copies d'un bloc que le lecteur Matroska peut tenir à la fois (brut ou fenêtre agrandie, enfant Block d'un
#: BlockGroup en flux, charge encodée, frames lacées).
READER_COPIES = 4
#: Seul élément de BlockGroup lu pour les sous-titres image (durée) : références et annexes parcourues sans être gardées.
GROUP_DURATION_ONLY = frozenset({0x9B})


class BlockReserves:
    """Tampons des blocs d'une lecture Matroska : chaque bloc réservé avant sa lecture (:data:`READER_COPIES` × sa
    taille), rendu quand le lecteur a livré le bloc suivant (il a alors lâché ses tampons) ou à la fin."""

    def __init__(self, temporary: Callable[[int], None]) -> None:
        self._temporary = temporary
        self._held: list[int] = []

    def before(self, size: int) -> None:
        reserve = READER_COPIES * max(0, int(size))
        self._temporary(reserve)
        self._held.append(reserve)

    def arrived(self) -> None:
        """Première frame d'un bloc livrée : réserves des blocs précédents rendues."""
        while len(self._held) > 1:
            self._temporary(-self._held.pop(0))

    def close(self) -> None:
        while self._held:
            self._temporary(-self._held.pop())


#: Avertissements détaillés gardés par lecture ; les suivants sont seulement comptés.
WARNINGS_LIMIT = 200


class BoundedWarnings(list[str]):
    """Avertissements d'une lecture, mémoire bornée : au-delà de :data:`WARNINGS_LIMIT`, comptés sans être gardés."""

    def __init__(self, limit: int = WARNINGS_LIMIT) -> None:
        super().__init__()
        self.limit = limit
        self.omitted = 0

    def append(self, message: str) -> None:
        if len(self) < self.limit:
            super().append(message)
        else:
            self.omitted += 1

    def extend(self, messages: Iterable[str]) -> None:
        for message in messages:
            self.append(message)

    def summary(self) -> tuple[str, ...]:
        """Avertissements gardés, puis le nombre de ceux qui ne l'ont pas été."""
        tail = (f"… {self.omitted} autre(s) avertissement(s) non détaillé(s).",) if self.omitted else ()
        return (*self, *tail)


def warnings_tuple(warnings: list[str]) -> tuple[str, ...]:
    return warnings.summary() if isinstance(warnings, BoundedWarnings) else tuple(warnings)


_K = TypeVar("_K", bound=Hashable)
_V = TypeVar("_V")


class BudgetCache(Generic[_K, _V]):
    """Cache LRU borné en entrées dont les octets sont tenus sur un budget ; sans place, l'entrée n'est pas gardée.
    :meth:`clear` rend tout (fin de lecture)."""

    def __init__(self, budget: DecodeBudget, capacity: int, size: Callable[[_V], int]) -> None:
        self._budget = budget
        self._capacity = capacity
        self._size = size
        self._entries: OrderedDict[_K, tuple[_V, int]] = OrderedDict()

    def get(self, key: _K) -> _V | None:
        found = self._entries.get(key)
        if found is None:
            return None
        self._entries.move_to_end(key)
        return found[0]

    def put(self, key: _K, value: _V) -> None:
        self._drop(key)
        size = self._size(value) + CACHE_ENTRY_OVERHEAD
        if not self._budget.hold(size):
            return
        self._entries[key] = (value, size)
        if len(self._entries) > self._capacity:
            self._drop(next(iter(self._entries)))

    def _drop(self, key: _K) -> None:
        found = self._entries.pop(key, None)
        if found is not None:
            self._budget.release(found[1])

    def clear(self) -> None:
        held = sum(size for _value, size in self._entries.values())
        self._entries.clear()
        self._budget.release(held)

    def __len__(self) -> int:
        return len(self._entries)


__all__ = ["BlockReserves", "GROUP_DURATION_ONLY", "BoundedWarnings", "BudgetCache", "BudgetExceeded", "CACHE_ENTRY_OVERHEAD", "DEFAULT_DECODE_BUDGET_BYTES", "DecodeBudget", "READER_COPIES", "WARNINGS_LIMIT", "warnings_tuple"]
