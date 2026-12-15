"""Magasin des pistes image : plafond partagé, réservations, lectures partagées, épingles, refus explicites."""
from __future__ import annotations

import threading
import time

import pytest

from core.subtitles.budget import BudgetCache, BudgetExceeded, DecodeBudget
from core.subtitles.cues import SubtitleSyncError
from core.subtitles.store import StoreRefused, SubtitleTrackStore, TrackLoad, TrackRequest

MIB = 1024 * 1024


class _Peak(SubtitleTrackStore):
    """Magasin dont le plafond relève sa plus forte occupation."""

    def __init__(self, limit: int) -> None:
        super().__init__(limit)
        self.peak = 0
        hold = self.ceiling.hold

        def tracked(size: int) -> bool:
            done = hold(size)
            self.peak = max(self.peak, self.ceiling.used)
            return done

        self.ceiling.hold = tracked  # type: ignore[method-assign]


def _reader(size: int, *, value: object = None, calls: list | None = None, started: threading.Event | None = None,
            release: threading.Event | None = None, chunks: int = 4):
    """Lecture qui garde ``size`` octets en ``chunks`` morceaux (``release`` : attend avant de finir)."""
    def read(load: TrackLoad) -> object:
        if calls is not None:
            calls.append(load)
        if started is not None:
            started.set()
        for rank in range(chunks):
            load.grow(size * (rank + 1) // chunks - size * rank // chunks)
        while release is not None and not release.wait(0.01):
            if load.cancel_event.is_set():
                raise SubtitleSyncError("Lecture annulée.")
        return value if value is not None else size
    return read


def _until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "délai dépassé"
        time.sleep(0.01)


# ── Budget ──────────────────────────────────────────────────────────────────────────────────────────────────────
def test_child_budget_charges_its_parent_and_reclaims_before_refusing() -> None:
    freed: list[int] = []
    reclaimable = [30]  # entrée du parent que la récupération peut rendre

    def reclaim(missing: int) -> None:
        freed.append(missing)
        if reclaimable:
            parent.release(reclaimable.pop())

    parent = DecodeBudget(100, reclaim=reclaim)
    child = DecodeBudget(80, parent=parent)
    assert parent.hold(30) and parent.hold(40)
    assert child.hold(20) and parent.used == 90 and child.used == 20
    assert child.hold(25) and freed == [15] and parent.used == 85 and child.used == 45
    assert child.hold(30) is False  # plus rien à récupérer : rien débité, ni l'enfant ni le parent
    assert freed == [15, 15] and parent.used == 85 and child.used == 45
    with pytest.raises(BudgetExceeded):
        with child.reserve(36):  # plafond propre de l'enfant
            pass
    child.release(45)
    assert child.used == 0 and parent.used == 40


def test_budget_cache_holds_its_entries_and_skips_them_without_room() -> None:
    budget = DecodeBudget(2000)
    cache: BudgetCache[str, bytes] = BudgetCache(budget, 2, len)
    cache.put("a", b"x" * 500)
    cache.put("b", b"x" * 500)
    assert budget.used == 1000 + 512 and len(cache) == 2
    cache.put("c", b"x" * 100)  # la plus ancienne sort, ses octets reviennent
    assert cache.get("a") is None and budget.used == 500 + 100 + 512
    cache.put("d", b"x" * 5000)  # au-delà du budget : non gardée, rien d'autre ne change
    assert cache.get("d") is None and len(cache) == 2
    cache.clear()
    assert budget.used == 0 and len(cache) == 0


# ── Magasin ─────────────────────────────────────────────────────────────────────────────────────────────────────
def test_tracks_are_read_once_kept_by_bytes_and_evicted_oldest_first() -> None:
    store = SubtitleTrackStore(100)
    calls: list = []
    assert store.get(TrackRequest("a", _reader(40, calls=calls), 40)) == 40
    assert store.get(TrackRequest("a", _reader(40, calls=calls), 40)) == 40 and len(calls) == 1
    store.get(TrackRequest("b", _reader(40), 40))
    assert store.used == 80 and set(store.cached()) == {"a", "b"}
    store.get(TrackRequest("c", _reader(40), 40))  # « a » le plus ancien laisse sa place
    assert set(store.cached()) == {"b", "c"} and store.used == 80


def test_pinned_tracks_stay_and_a_full_store_refuses_without_waiting() -> None:
    store = SubtitleTrackStore(100)
    store.get(TrackRequest("a", _reader(60), 60), pin=True)
    started = time.monotonic()
    with pytest.raises(StoreRefused, match="pistes affichées"):
        store.get(TrackRequest("b", _reader(60), 60))
    assert time.monotonic() - started < 1 and store.used == 60 and store.cached() == {"a": (60, 1)}
    store.unpin("a")
    assert store.get(TrackRequest("b", _reader(60), 60)) == 60 and set(store.cached()) == {"b"}


def test_estimate_is_reserved_before_reading_and_bytes_beyond_it_are_counted() -> None:
    store = SubtitleTrackStore(100)
    seen: list[int] = []

    def read(load: TrackLoad) -> str:
        seen.append(store.used)  # réservation faite avant la lecture
        load.grow(10)
        seen.append(store.used)
        load.grow(40)  # 50 > 30 réservés : 20 de plus débités
        seen.append(store.used)
        return "piste"

    assert store.get(TrackRequest("a", read, 30)) == "piste"
    assert seen == [30, 30, 50] and store.cached() == {"a": (50, 0)} and store.used == 50
    store.get(TrackRequest("b", _reader(8), 40))  # réservation plus grande que l'utile : le reste est rendu
    assert store.used == 58


def test_overflow_while_reading_without_statistics_is_refused_and_released() -> None:
    store = SubtitleTrackStore(100)
    store.get(TrackRequest("pinned", _reader(30), 30), pin=True)
    with pytest.raises(StoreRefused, match="pendant la lecture"):
        store.get(TrackRequest("big", _reader(120, chunks=12)))
    assert store.used == 30 and set(store.cached()) == {"pinned"}


def test_track_announced_beyond_the_ceiling_is_refused_before_reading() -> None:
    store = SubtitleTrackStore(100)
    calls: list = []
    with pytest.raises(StoreRefused, match="au-delà du plafond"):
        store.get(TrackRequest("a", _reader(10, calls=calls), 101, at_least=True))
    assert not calls and store.used == 0
    assert store.get(TrackRequest("b", _reader(10), 101)) == 10  # estimation non bornée : bornée au plafond


def test_pair_that_cannot_fit_together_is_refused_at_once_and_releases_everything() -> None:
    store = SubtitleTrackStore(512 * MIB)
    calls: list = []
    first = TrackRequest("ref", _reader(300 * MIB, calls=calls), 300 * MIB, at_least=True)
    second = TrackRequest("target", _reader(300 * MIB, calls=calls), 300 * MIB, at_least=True)
    started = time.monotonic()
    with pytest.raises(StoreRefused, match="ensemble"):
        store.get_pair(first, second)
    assert time.monotonic() - started < 1 and not calls and store.used == 0
    # Référence déjà gardée : la cible ne peut l'y rejoindre, la référence reste disponible et non épinglée.
    store.get(TrackRequest("ref", _reader(300 * MIB), 300 * MIB))
    with pytest.raises(StoreRefused, match="ensemble"):
        store.get_pair(first, second)
    assert store.cached() == {"ref": (300 * MIB, 0)} and store.used == 300 * MIB


def test_pair_is_returned_together_and_pinned_on_request() -> None:
    store = SubtitleTrackStore(100)
    ref, target = store.get_pair(TrackRequest("ref", _reader(40, value="r"), 40),
                                 TrackRequest("target", _reader(40, value="c"), 40), pin=True)
    assert (ref, target) == ("r", "c") and store.cached() == {"ref": (40, 1), "target": (40, 1)}


def test_cancelled_requester_releases_everything() -> None:
    store = SubtitleTrackStore(100)
    cancel, started, release = threading.Event(), threading.Event(), threading.Event()
    calls: list[TrackLoad] = []
    errors: list[BaseException] = []

    def ask() -> None:
        try:
            store.get(TrackRequest("a", _reader(40, calls=calls, started=started, release=release), 60),
                      cancel_event=cancel)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=ask)
    thread.start()
    assert started.wait(5)
    cancel.set()
    thread.join(5)
    assert isinstance(errors[0], SubtitleSyncError) and "annulée" in str(errors[0])
    _until(lambda: store.used == 0)
    assert calls[0].cancel_event.is_set() and store.cached() == {}


def test_shared_read_continues_when_the_first_requester_cancels() -> None:
    store = SubtitleTrackStore(100)
    cancel_first, started, release = threading.Event(), threading.Event(), threading.Event()
    calls: list[TrackLoad] = []
    results: dict[str, object] = {}
    request = TrackRequest("a", _reader(40, value="piste", calls=calls, started=started, release=release), 40)

    def ask(name: str, cancel: threading.Event | None) -> None:
        try:
            results[name] = store.get(request, cancel_event=cancel)
        except BaseException as exc:
            results[name] = exc

    first = threading.Thread(target=ask, args=("first", cancel_first))
    first.start()
    assert started.wait(5)
    second = threading.Thread(target=ask, args=("second", None))
    second.start()
    _until(lambda: store._loads["a"].requesters == 2)
    cancel_first.set()
    first.join(5)
    assert isinstance(results["first"], SubtitleSyncError) and not calls[0].cancel_event.is_set()
    release.set()
    second.join(5)
    assert results["second"] == "piste" and len(calls) == 1 and store.cached() == {"a": (40, 0)}


def test_admission_waits_for_a_load_in_flight_then_takes_its_place() -> None:
    store = SubtitleTrackStore(100)
    started, release = threading.Event(), threading.Event()
    results: list[object] = []
    first = threading.Thread(target=lambda: results.append(
        store.get(TrackRequest("a", _reader(80, started=started, release=release), 80))))
    first.start()
    assert started.wait(5)
    second = threading.Thread(target=lambda: results.append(store.get(TrackRequest("b", _reader(50), 50))))
    second.start()
    time.sleep(0.3)
    assert second.is_alive()  # « a » en cours peut encore libérer de la place : attente
    release.set()
    first.join(5)
    second.join(5)
    assert sorted(results, key=str) == [50, 80] and set(store.cached()) == {"b"} and store.used == 50


def test_a_track_still_held_by_its_requester_makes_the_admission_wait(monkeypatch) -> None:
    """Lecture finie, demandeur pas encore reparti : aucune lecture en cours, mais la place va revenir."""
    store = SubtitleTrackStore(100)
    entered, proceed = threading.Event(), threading.Event()
    settle = store._settle

    def slow(key, pin) -> None:
        if key == "a":
            entered.set()
            proceed.wait(5)
        settle(key, pin)

    monkeypatch.setattr(store, "_settle", slow)
    first = threading.Thread(target=lambda: store.get(TrackRequest("a", _reader(80), 80)))
    first.start()
    assert entered.wait(5) and not store._loads
    results: list[object] = []
    second = threading.Thread(target=lambda: results.append(store.get(TrackRequest("b", _reader(50), 50))))
    second.start()
    time.sleep(0.3)
    assert second.is_alive()
    proceed.set()
    first.join(5)
    second.join(5)
    assert results == [50] and set(store.cached()) == {"b"}


def test_errors_are_passed_to_every_requester_and_nothing_is_kept() -> None:
    store = SubtitleTrackStore(100)

    def broken(load: TrackLoad) -> object:
        load.grow(20)
        raise SubtitleSyncError("Blocs illisibles.")

    with pytest.raises(SubtitleSyncError, match="illisibles"):
        store.get(TrackRequest("a", broken, 10))
    assert store.used == 0 and store.cached() == {}


def test_a_season_of_episodes_and_concurrent_reads_stay_under_the_ceiling() -> None:
    store = _Peak(512 * MIB)
    for episode in range(10):  # saison : un épisode après l'autre, les plus anciens sortent
        store.get(TrackRequest(("episode", episode), _reader(120 * MIB), 100 * MIB))
    assert store.peak <= store.limit and store.used <= store.limit and len(store.cached()) == 4
    errors: list[BaseException] = []

    def ask(rank: int) -> None:
        try:
            store.get(TrackRequest(("concurrent", rank), _reader(90 * MIB, chunks=9), 50 * MIB))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=ask, args=(rank,)) for rank in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert store.peak <= store.limit and store.used <= store.limit
    assert all(isinstance(error, StoreRefused) for error in errors)
    assert store.used == sum(size for size, _pins in store.cached().values())


def test_byte_accounts_are_counted_and_returned() -> None:
    store = SubtitleTrackStore(100)
    with store.account() as account:
        account.add(60)
        with pytest.raises(BudgetExceeded):
            account.add(50)
        assert store.used == 60
        account.clear()
        account.add(90)
    assert store.used == 0
