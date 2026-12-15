"""Pistes de sous-titres image gardées en mémoire sous un plafond par processus (512 Mio), LRU en octets.

Taille estimée réservée avant la lecture, octets comptés au fil de la lecture ; lecture partagée entre demandeurs ;
pistes affichées épinglées ; tout dépassement refusé explicitement, jamais d'attente sans issue.
"""
from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable, Hashable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from .budget import DEFAULT_DECODE_BUDGET_BYTES, BudgetExceeded, DecodeBudget
from .cues import CANCELLED_MESSAGE, SubtitleSyncError

#: Plafond par processus : charges, objets, empreintes et caches de lecture des pistes image, octets décompressés des
#: lectures natives de pistes texte.
STORE_LIMIT_BYTES = 512 * 1024 * 1024
_WAIT_S = 0.1


class StoreRefused(SubtitleSyncError):
    """Piste refusée : elle ne tient pas sous le plafond de mémoire des sous-titres."""


def _mib(size: int) -> str:
    return f"{size / (1024 * 1024):.0f} Mio"


class TrackLoad:
    """Chargement en cours, vu par sa lecture : annulation, budget des temporaires, octets gardés (:meth:`grow`)."""

    def __init__(self, ceiling: DecodeBudget, reserved: int) -> None:
        self.cancel_event = threading.Event()
        self.budget = DecodeBudget(DEFAULT_DECODE_BUDGET_BYTES, parent=ceiling)
        self._ceiling = ceiling
        self._reserved = reserved
        self._extra = 0
        self.kept = 0

    @property
    def held(self) -> int:
        return self._reserved + self._extra

    def grow(self, size: int) -> None:
        """Compte ``size`` octets gardés ; au-delà de la réservation, débités sur le plafond ou refus."""
        self.kept += max(0, int(size))
        beyond = self.kept - self.held
        if beyond > 0:
            if not self._ceiling.hold(beyond):
                raise StoreRefused(f"Sous-titres : piste refusée, plafond de mémoire ({_mib(self._ceiling.limit)}) "
                                   f"atteint pendant la lecture ({_mib(self.kept)} lus).")
            self._extra += beyond


@dataclass(frozen=True)
class TrackRequest:
    """Piste demandée : clé (identités des fichiers, piste, version du lecteur), lecture, taille attendue.

    ``estimate`` : octets attendus d'après les statistiques (0 : inconnus) ; ``at_least`` : borne basse (une piste
    annoncée au-delà du plafond est refusée avant toute lecture)."""

    key: Hashable
    read: Callable[[TrackLoad], Any]
    estimate: int = 0
    at_least: bool = False


@dataclass
class _Entry:
    """Piste gardée : ``pins`` épingles durables (studios), ``holds`` appels en cours qui la retiennent."""

    value: Any
    size: int
    pins: int = 0
    holds: int = 0


@dataclass
class _Pending:
    """Lecture en cours (``load``) ou piste déjà gardée au moment de la demande (``load`` absent)."""

    load: TrackLoad | None
    requesters: int = 1
    done: threading.Event = field(default_factory=threading.Event)
    error: BaseException | None = None


class ByteAccount:
    """Octets comptés au fil d'une lecture sous le plafond partagé, rendus à la sortie du bloc ``with``."""

    def __init__(self, store: SubtitleTrackStore) -> None:
        self._store = store
        self.held = 0

    def add(self, size: int) -> None:
        """Compte ``size`` octets ; :class:`BudgetExceeded` (rien compté) si le plafond serait dépassé."""
        size = max(0, int(size))
        if not self._store.ceiling.hold(size):
            raise BudgetExceeded(f"plafond de mémoire des sous-titres ({_mib(self._store.limit)}) atteint")
        self.held += size

    def clear(self) -> None:
        self._store.ceiling.release(self.held)
        self.held = 0

    def __enter__(self) -> ByteAccount:
        self._store._open(1)
        return self

    def __exit__(self, *_exc: object) -> None:
        self.clear()
        self._store._open(-1)


class SubtitleTrackStore:
    """Pistes chargées (LRU en octets), chargements en cours et comptes de lecture sous un même plafond."""

    def __init__(self, limit_bytes: int = STORE_LIMIT_BYTES) -> None:
        self._lock = threading.RLock()
        self._changed = threading.Condition(self._lock)
        self._entries: OrderedDict[Hashable, _Entry] = OrderedDict()
        self._loads: dict[Hashable, _Pending] = {}
        self._accounts = 0
        self.ceiling = DecodeBudget(limit_bytes, reclaim=self._reclaim)

    @property
    def limit(self) -> int:
        return self.ceiling.limit

    @property
    def used(self) -> int:
        return self.ceiling.used

    def cached(self) -> dict[Hashable, tuple[int, int]]:
        """Pistes gardées : clé → (octets, épingles)."""
        with self._lock:
            return {key: (entry.size, entry.pins) for key, entry in self._entries.items()}

    def account(self) -> ByteAccount:
        return ByteAccount(self)

    def _open(self, delta: int) -> None:
        with self._changed:
            self._accounts += delta
            self._changed.notify_all()

    def _reclaim(self, missing: int) -> None:
        """Pistes non épinglées les plus anciennes retirées jusqu'à libérer ``missing`` octets."""
        freed = 0
        with self._lock:
            for key in list(self._entries):
                if freed >= missing:
                    break
                entry = self._entries[key]
                if not entry.pins and not entry.holds:
                    del self._entries[key]
                    freed += entry.size
        self.ceiling.release(freed)

    def pin(self, key: Hashable) -> bool:
        """Épingle une piste gardée (studio qui l'affiche) ; ``False`` si elle ne l'est pas."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                entry.pins += 1
            return entry is not None

    def unpin(self, key: Hashable) -> None:
        with self._changed:
            entry = self._entries.get(key)
            if entry is not None and entry.pins:
                entry.pins -= 1
                self._changed.notify_all()

    def get(self, request: TrackRequest, *, cancel_event: threading.Event | None = None, pin: bool = False) -> Any:
        """Piste gardée, sinon lue (lecture en cours rejointe) ; ``pin`` : épinglée au retour."""
        return self.get_many([request], cancel_event=cancel_event, pin=pin)[0]

    def get_pair(self, first: TrackRequest, second: TrackRequest, *, cancel_event: threading.Event | None = None,
                 pin: bool = False) -> tuple[Any, Any]:
        """Référence et cible admises ensemble ; si elles ne peuvent cohabiter sous le plafond : refus immédiat."""
        values = self.get_many([first, second], cancel_event=cancel_event, pin=pin)
        return values[0], values[1]

    def get_many(self, requests: Sequence[TrackRequest], *, cancel_event: threading.Event | None = None,
                 pin: bool = False) -> list[Any]:
        """Pistes admises ensemble (une seule lecture par clé) ; refus immédiat si elles ne tiennent pas ensemble
        sous le plafond, attente tant que d'autres lectures en cours peuvent libérer de la place."""
        unique = list({request.key: request for request in requests}.values())
        for request in unique:
            if request.at_least and request.estimate > self.limit:
                raise StoreRefused(f"Sous-titres : piste de {_mib(request.estimate)} refusée, au-delà du plafond de "
                                   f"mémoire ({_mib(self.limit)}).")
        joined = self._admit(unique, cancel_event)
        pinned: list[Hashable] = []
        try:
            for key, pending in joined.items():
                self._wait(key, pending, cancel_event)
                pinned.append(key)
            with self._lock:
                values = {key: self._entries[key].value for key in joined}
        finally:
            for key in joined:
                if key in pinned:
                    self._settle(key, pin)
                else:
                    self._leave(key, joined[key])
        return [values[request.key] for request in requests]

    def _admit(self, requests: list[TrackRequest], cancel_event: threading.Event | None) -> dict[Hashable, _Pending]:
        """Chaque clé épinglée (gardée) ou rejointe (en cours) ; les manquantes réservées ensemble puis lancées."""
        while True:
            with self._changed:
                joined: dict[Hashable, _Pending] = {}
                missing: list[TrackRequest] = []
                present = 0
                for request in requests:
                    entry = self._entries.get(request.key)
                    pending = self._loads.get(request.key)
                    if entry is not None:
                        entry.holds += 1
                        self._entries.move_to_end(request.key)
                        joined[request.key] = _Pending(None, 0)
                        joined[request.key].done.set()
                        present += entry.size
                    elif pending is not None:
                        pending.requesters += 1
                        joined[request.key] = pending
                        present += pending.load.held if pending.load is not None else 0
                    else:
                        missing.append(request)
                need = sum(min(request.estimate, self.limit) for request in missing)
                if missing and present + need > self.limit:
                    self._undo(joined)
                    raise StoreRefused(f"Sous-titres : pistes refusées, elles ne tiennent pas ensemble sous le "
                                       f"plafond de mémoire ({_mib(present + need)} pour {_mib(self.limit)}).")
                if not missing or self.ceiling.hold(need):
                    for request in missing:
                        joined[request.key] = self._start(request)
                    return joined
                self._undo(joined)
                # Place que d'autres peuvent rendre : lectures en cours, comptes ouverts, pistes retenues par un appel.
                waiting = (any(key not in joined for key in self._loads) or self._accounts > 0
                           or any(entry.holds for entry in self._entries.values()))
                if not waiting:
                    raise StoreRefused(f"Sous-titres : mémoire occupée par les pistes affichées ({_mib(self.used)} "
                                       f"sur {_mib(self.limit)}) ; piste refusée.")
                self._changed.wait(_WAIT_S)
            if cancel_event is not None and cancel_event.is_set():
                raise SubtitleSyncError(CANCELLED_MESSAGE)

    def _undo(self, joined: dict[Hashable, _Pending]) -> None:
        for key, pending in joined.items():
            self._leave(key, pending)

    def _start(self, request: TrackRequest) -> _Pending:
        pending = _Pending(TrackLoad(self.ceiling, min(request.estimate, self.limit)))
        self._loads[request.key] = pending
        thread = threading.Thread(target=self._run, args=(request, pending), name="subtitle-track-load",
                                  daemon=True)
        thread.start()
        return pending

    def _run(self, request: TrackRequest, pending: _Pending) -> None:
        load = pending.load
        assert load is not None
        value: Any = None
        error: BaseException | None = None
        try:
            value = request.read(load)
        except BaseException as exc:  # transmise aux demandeurs
            error = exc
        with self._changed:  # épingles des demandeurs restants, octets rendus, puis fin annoncée : un seul temps
            if self._loads.get(request.key) is pending:
                del self._loads[request.key]
            release = load.held
            entry = self._entries.get(request.key)
            if error is None and entry is None:
                self._entries[request.key] = _Entry(value, load.kept, holds=pending.requesters)
                release -= load.kept
            elif error is None and entry is not None:  # même piste déjà gardée (lecture relancée) : la première reste
                entry.holds += pending.requesters
            self.ceiling.release(release)
            pending.error = error
            pending.done.set()
            self._changed.notify_all()

    def _wait(self, key: Hashable, pending: _Pending, cancel_event: threading.Event | None) -> None:
        while not pending.done.wait(_WAIT_S):
            if cancel_event is not None and cancel_event.is_set():
                raise SubtitleSyncError(CANCELLED_MESSAGE)
        if pending.error is not None:
            raise pending.error

    def _settle(self, key: Hashable, pin: bool) -> None:
        """Fin d'un appel servi : retenue rendue, épingle durable si demandée."""
        with self._changed:
            entry = self._entries.get(key)
            if entry is not None:
                entry.holds = max(0, entry.holds - 1)
                entry.pins += 1 if pin else 0
            self._changed.notify_all()

    def _leave(self, key: Hashable, pending: _Pending) -> None:
        """Demandeur parti : retenue rendue si la piste est gardée, sinon lecture abandonnée sans demandeur."""
        with self._changed:
            if pending.done.is_set():
                entry = self._entries.get(key)
                if entry is not None and pending.error is None and entry.holds:
                    entry.holds -= 1
            else:
                pending.requesters -= 1
                if pending.requesters <= 0 and pending.load is not None:
                    pending.load.cancel_event.set()
                    if self._loads.get(key) is pending:
                        del self._loads[key]
            self._changed.notify_all()

    def discard(self, keys: Iterable[Hashable]) -> None:
        """Pistes non épinglées retirées (fichier modifié, fin de saison)."""
        freed = 0
        with self._lock:
            for key in keys:
                entry = self._entries.get(key)
                if entry is not None and not entry.pins and not entry.holds:
                    del self._entries[key]
                    freed += entry.size
        self.ceiling.release(freed)


_shared: SubtitleTrackStore | None = None
_shared_lock = threading.Lock()


def shared_store() -> SubtitleTrackStore:
    """Magasin du processus (créé au premier appel)."""
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = SubtitleTrackStore()
        return _shared


__all__ = ["ByteAccount", "STORE_LIMIT_BYTES", "StoreRefused", "SubtitleTrackStore", "TrackLoad", "TrackRequest",
           "shared_store"]
