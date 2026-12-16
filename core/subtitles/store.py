"""Pistes de sous-titres image gardées en mémoire sous un plafond par processus (512 Mio), LRU en octets.

Taille estimée réservée avant la lecture, octets comptés au fil de la lecture ; lecture partagée entre demandeurs ;
pistes affichées épinglées ; tout dépassement refusé explicitement, jamais d'attente sans issue.
"""
from __future__ import annotations

import copy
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
    """Chargement en cours, vu par sa lecture : annulation, budget des temporaires, octets gardés (:meth:`grow`) et
    tampons rendus avant la fin (:meth:`grow_temporary`)."""

    def __init__(self, ceiling: DecodeBudget, reserved: int) -> None:
        self.cancel_event = threading.Event()
        self.budget = DecodeBudget(DEFAULT_DECODE_BUDGET_BYTES, parent=ceiling)
        self._ceiling = ceiling
        self._reserved = reserved
        self._extra = 0
        self.kept = 0  # gardés + temporaires
        self.durable = 0
        self.temporary = 0

    @property
    def held(self) -> int:
        return self._reserved + self._extra

    @property
    def reserved(self) -> int:
        """Estimation réservée avant la lecture."""
        return self._reserved

    @property
    def floor(self) -> int:
        """Borne basse de la piste finale : estimation réservée ou octets déjà gardés (tampons exclus)."""
        return max(self._reserved, self.durable)

    def grow(self, size: int) -> None:
        """Compte ``size`` octets gardés (négatif : rendus) ; voir :meth:`_debit`."""
        self._debit(int(size))
        self.durable += int(size)

    def grow_temporary(self, size: int) -> None:
        """Compte ``size`` octets d'un tampon rendu avant la fin de la lecture (négatif : rendus)."""
        self._debit(int(size))
        self.temporary += int(size)

    def settle(self, size: int) -> None:
        """``size`` octets d'un tampon devenus gardés (objet affiché) : transfert sans toucher au plafond."""
        self.temporary -= int(size)
        self.durable += int(size)

    def _debit(self, size: int) -> None:
        """Au-delà de la réservation, débit sur le plafond ou refus (rien de compté) ; rendus : le débit au-delà de la
        réservation revient au plafond."""
        if size < 0:
            self.kept += size  # jamais négatif si chaque débit est rendu une seule fois
            give = min(self._extra, self.held - self.kept)
            if give > 0:
                self._extra -= give
                self._ceiling.release(give)
            return
        beyond = self.kept + size - self.held
        if beyond > 0:
            if not self._ceiling.hold(beyond):
                raise StoreRefused(f"Sous-titres : piste refusée, plafond de mémoire ({_mib(self._ceiling.limit)}) "
                                   f"atteint pendant la lecture ({_mib(self.kept + size)} lus).")
            self._extra += beyond
        self.kept += size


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
    published: bool = False  # piste gardée, une retenue par demandeur restant
    abandoned: bool = False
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

    def reserve(self, size: int, cancel_event: threading.Event | None = None) -> None:
        """Comme :meth:`add`, en attendant que d'autres rendent de la place ; :class:`StoreRefused` si aucune attente
        ne peut aboutir (pistes épinglées, rien en cours)."""
        size = max(0, int(size))
        self._store._wait_hold(size, cancel_event)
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
        self._orphans = 0  # lectures abandonnées pas encore terminées (leurs octets reviendront)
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

    def knows(self, key: Hashable) -> bool:
        """Piste gardée ou en cours de lecture : une demande la rejoindra sans rien relire."""
        with self._lock:
            return key in self._entries or key in self._loads

    def _wait_hold(self, size: int, cancel_event: threading.Event | None) -> None:
        """Débit de ``size`` octets pour un compte ouvert, en attendant tant que d'autres peuvent rendre de la place."""
        while True:
            if self.ceiling.hold(size):
                return
            with self._changed:
                pinned = sum(entry.size for entry in self._entries.values() if entry.pins)
                waiting = (bool(self._loads) or self._accounts > 1 or self._orphans > 0
                           or any(entry.holds for entry in self._entries.values()))
                if pinned + size > self.limit or not waiting:
                    raise StoreRefused(f"Sous-titres : mémoire occupée ({_mib(self.used)} sur {_mib(self.limit)}) ; "
                                       f"{_mib(size)} refusés.")
                self._changed.wait(_WAIT_S)
            _check(cancel_event)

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
        _check(cancel_event)
        for request in unique:
            if request.at_least and request.estimate > self.limit:
                raise StoreRefused(f"Sous-titres : piste de {_mib(request.estimate)} refusée, au-delà du plafond de "
                                   f"mémoire ({_mib(self.limit)}).")
        joined = self._admit(unique, cancel_event)
        served = False
        try:
            self._wait_all(joined, cancel_event)
            with self._lock:
                values = {key: self._entries[key].value for key in joined}
            served = True
        finally:  # épingles posées seulement si tout l'appel est servi
            for key, pending in joined.items():
                self._leave(key, pending, pin=served and pin)
        return [values[request.key] for request in requests]

    def _admit(self, requests: list[TrackRequest], cancel_event: threading.Event | None) -> dict[Hashable, _Pending]:
        """Chaque clé retenue (gardée) ou rejointe (en cours) ; les manquantes réservées ensemble puis lancées."""
        while True:
            with self._changed:
                joined, missing, present = self._classify(requests)
                need = sum(min(request.estimate, self.limit) for request in missing)
                if missing and present + need > self.limit:
                    self._undo(joined, notify=False)
                    raise StoreRefused(f"Sous-titres : pistes refusées, elles ne tiennent pas ensemble sous le "
                                       f"plafond de mémoire ({_mib(present + need)} pour {_mib(self.limit)}).")
                # Pistes épinglées hors de la demande : aucune attente ne leur fera de place.
                pinned = sum(entry.size for key, entry in self._entries.items() if entry.pins and key not in joined)
                if missing and pinned + present + need > self.limit:
                    self._undo(joined, notify=False)
                    raise StoreRefused(f"Sous-titres : mémoire occupée par les pistes affichées ({_mib(pinned)} sur "
                                       f"{_mib(self.limit)}) ; pistes refusées.")
                if not missing or self.ceiling.hold(need):
                    try:
                        for request in missing:
                            joined[request.key] = self._start(request)
                    except BaseException:  # fil non démarré : réservations non transmises rendues, le reste défait
                        self.ceiling.release(sum(min(request.estimate, self.limit) for request in missing
                                                 if request.key not in joined))
                        self._undo(joined)
                        raise
                    return joined
                self._undo(joined, notify=False)  # retenues provisoires rendues : rien de neuf pour les autres
                # Place qui peut revenir : lectures en cours (débits temporaires compris, même rejointes) ou abandonnées,
                # comptes, pistes retenues par d'autres appels.
                waiting = (bool(self._loads) or self._accounts > 0 or self._orphans > 0
                           or any(entry.holds for entry in self._entries.values()))
                if not waiting:
                    raise StoreRefused(f"Sous-titres : mémoire occupée par les pistes affichées ({_mib(self.used)} "
                                       f"sur {_mib(self.limit)}) ; piste refusée.")
                self._changed.wait(_WAIT_S)
            _check(cancel_event)

    def _classify(self, requests: list[TrackRequest]) -> tuple[dict[Hashable, _Pending], list[TrackRequest], int]:
        """Sous le verrou : pistes gardées retenues, lectures en cours rejointes, pistes manquantes, et borne basse des
        présentes (cadre à part : aucune piste n'est retenue par la trace d'un refus d'admission)."""
        joined: dict[Hashable, _Pending] = {}
        missing: list[TrackRequest] = []
        present = 0
        for request in requests:
            entry = self._entries.get(request.key)
            pending = self._loads.get(request.key)
            if entry is not None:
                entry.holds += 1
                self._entries.move_to_end(request.key)
                joined[request.key] = _Pending(None, 0, published=True)
                joined[request.key].done.set()
                present += entry.size
            elif pending is not None:
                pending.requesters += 1
                joined[request.key] = pending
                present += pending.load.floor if pending.load is not None else 0
            else:
                missing.append(request)
        return joined, missing, present

    def _undo(self, joined: dict[Hashable, _Pending], *, notify: bool = True) -> None:
        for key, pending in joined.items():
            self._leave(key, pending, notify=notify)

    def _start(self, request: TrackRequest) -> _Pending:
        pending = _Pending(TrackLoad(self.ceiling, min(request.estimate, self.limit)))
        thread = threading.Thread(target=self._run, args=(request, pending), name="subtitle-track-load",
                                  daemon=True)
        self._loads[request.key] = pending
        try:
            thread.start()
        except BaseException:
            del self._loads[request.key]
            raise
        return pending

    def _run(self, request: TrackRequest, pending: _Pending) -> None:
        load = pending.load
        assert load is not None
        value: Any = None
        error: BaseException | None = None
        try:
            value = request.read(load)
        except BaseException as exc:  # transmise aux demandeurs, sans trace : les données lues ne sont pas retenues
            error = _detached(exc)
        with self._changed:  # retenues des demandeurs restants, octets rendus, puis fin annoncée : un seul temps
            owner = self._loads.get(request.key) is pending
            if owner:
                del self._loads[request.key]
            if pending.abandoned:
                self._orphans -= 1
            release = load.held
            leftover = load.budget.used  # réservations de décodage laissées par une erreur, rendues après détachement
            if leftover:
                load.budget.release(leftover)
            if error is None and owner:  # lecture abandonnée (sans demandeur) : jamais publiée
                entry = self._entries.get(request.key)
                if entry is None:
                    self._entries[request.key] = _Entry(value, load.durable, holds=pending.requesters)
                    release -= load.durable
                else:
                    entry.holds += pending.requesters
                pending.published = True
            self.ceiling.release(release)
            pending.error = error
            pending.done.set()
            self._changed.notify_all()

    def _wait_all(self, joined: dict[Hashable, _Pending], cancel_event: threading.Event | None) -> None:
        """Attente de toutes les lectures de l'appel ; la première en échec est remontée aussitôt."""
        with self._changed:
            while True:
                _check(cancel_event)
                failed = next((pending for pending in joined.values()
                               if pending.done.is_set() and pending.error is not None), None)
                if failed is not None:
                    _reraise(failed.error)
                if all(pending.done.is_set() for pending in joined.values()):
                    return
                self._changed.wait(_WAIT_S)

    def _leave(self, key: Hashable, pending: _Pending, *, pin: bool = False, notify: bool = True) -> None:
        """Demandeur parti : retenue rendue (épingle durable si ``pin``) si la piste lui est gardée, sinon lecture
        abandonnée quand il n'en reste aucun (annulée, suivie jusqu'à sa fin)."""
        with self._changed:
            if pending.done.is_set():
                entry = self._entries.get(key)
                if entry is not None and pending.published and entry.holds:
                    entry.holds -= 1
                    entry.pins += 1 if pin else 0
            else:
                pending.requesters -= 1
                if pending.requesters <= 0 and pending.load is not None:
                    pending.load.cancel_event.set()
                    if self._loads.get(key) is pending:
                        del self._loads[key]
                    pending.abandoned = True
                    self._orphans += 1
                    notify = True
            if notify:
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


def _check(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise SubtitleSyncError(CANCELLED_MESSAGE)


def _detached(error: BaseException) -> BaseException:
    """Exception sans trace ni chaîne : aucun cadre de la lecture (ni ses données) n'est retenu par les demandeurs."""
    try:
        clone = copy.copy(error)
    except Exception:  # exception non copiable : l'originale, détachée
        clone = error
    clone.__traceback__ = None
    clone.__cause__ = clone.__context__ = None
    clone.__suppress_context__ = True
    return clone


def _reraise(error: BaseException | None) -> None:
    """Erreur d'une lecture partagée relancée dans chaque demandeur (copie détachée : jamais la même trace)."""
    assert error is not None
    raise _detached(error)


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
