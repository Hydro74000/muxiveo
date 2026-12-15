"""Magasin des pistes image : plafond partagé, réservations, lectures partagées, épingles, refus explicites."""
from __future__ import annotations

import gc
import threading
import time
import weakref

import pytest

from core.subtitles.budget import BudgetCache, BudgetExceeded, DecodeBudget
from core.subtitles.cues import SubtitleSyncError
from core.subtitles.store import StoreRefused, SubtitleTrackStore, TrackLoad, TrackRequest

MIB = 1024 * 1024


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
    leave = store._leave

    def slow(key, pending, *, pin=False) -> None:
        if key == "a" and pending.done.is_set():
            entered.set()
            proceed.wait(5)
        leave(key, pending, pin=pin)

    monkeypatch.setattr(store, "_leave", slow)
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
    started, release = threading.Event(), threading.Event()
    calls: list[int] = []

    def broken(load: TrackLoad) -> object:
        calls.append(1)
        load.grow(20)
        started.set()
        release.wait(5)
        raise SubtitleSyncError("Blocs illisibles.")

    errors: list[BaseException] = []

    def ask() -> None:
        try:
            store.get(TrackRequest("a", broken, 10))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=ask) for _ in range(2)]
    threads[0].start()
    assert started.wait(5)
    threads[1].start()
    _until(lambda: store._loads["a"].requesters == 2)
    release.set()
    for thread in threads:
        thread.join(5)
    assert len(errors) == 2 and all(isinstance(error, SubtitleSyncError) and "illisibles" in str(error)
                                    for error in errors)
    assert errors[0] is not errors[1] and len(calls) == 1
    assert store.used == 0 and store.cached() == {} and not store._loads


def test_a_failed_or_cancelled_pair_pins_nothing() -> None:
    store = SubtitleTrackStore(100)
    store.get(TrackRequest("a", _reader(30), 30))

    def broken(load: TrackLoad) -> object:
        raise SubtitleSyncError("Blocs illisibles.")

    with pytest.raises(SubtitleSyncError):
        store.get_pair(TrackRequest("a", _reader(30), 30), TrackRequest("b", broken, 10), pin=True)
    assert store.cached() == {"a": (30, 0)} and store._entries["a"].holds == 0
    with pytest.raises(SubtitleSyncError):  # première piste lue par l'appel même, seconde en échec
        store.get_pair(TrackRequest("c", _reader(20), 20), TrackRequest("d", broken, 10), pin=True)
    assert store._entries.get("c") is None or store.cached()["c"][1] == 0
    cancel = threading.Event()
    started = threading.Event()
    threading.Timer(0.2, cancel.set).start()
    with pytest.raises(SubtitleSyncError, match="annulée"):
        store.get_pair(TrackRequest("a", _reader(30), 30),
                       TrackRequest("e", _reader(10, started=started, release=threading.Event()), 10),
                       pin=True, cancel_event=cancel)
    assert store.cached()["a"] == (30, 0) and store._entries["a"].holds == 0
    _until(lambda: not store._loads and store._orphans == 0)


def test_the_first_failure_of_a_pair_is_raised_without_waiting_for_the_other() -> None:
    store = SubtitleTrackStore(100)
    started = threading.Event()
    calls: list[TrackLoad] = []

    def broken(load: TrackLoad) -> object:
        started.wait(5)
        raise StoreRefused("Sous-titres : plafond de mémoire atteint pendant la lecture.")

    begun = time.monotonic()
    with pytest.raises(StoreRefused):
        store.get_pair(TrackRequest("blocked", _reader(20, calls=calls, started=started, release=threading.Event()),
                                    20),
                       TrackRequest("broken", broken, 20))
    assert time.monotonic() - begun < 2
    _until(lambda: store.used == 0 and not store._loads and store._orphans == 0)
    assert calls[0].cancel_event.is_set() and store.cached() == {}


def test_an_abandoned_load_is_never_published_and_its_bytes_make_admission_wait() -> None:
    store = SubtitleTrackStore(100)
    started, release, cancel = threading.Event(), threading.Event(), threading.Event()

    def stubborn(load: TrackLoad) -> object:  # ne regarde pas l'annulation
        load.grow(80)
        started.set()
        release.wait(5)
        return "a"

    first = threading.Thread(target=lambda: pytest.raises(SubtitleSyncError, store.get,
                                                          TrackRequest("a", stubborn, 80), cancel_event=cancel))
    first.start()
    assert started.wait(5)
    cancel.set()
    first.join(5)
    _until(lambda: store._orphans == 1 and not store._loads)
    results: list[object] = []
    second = threading.Thread(target=lambda: results.append(store.get(TrackRequest("b", _reader(50), 50))))
    second.start()
    time.sleep(0.3)
    assert second.is_alive()  # octets de la lecture abandonnée encore débités : attente, pas de refus
    release.set()
    second.join(5)
    assert results == [50] and set(store.cached()) == {"b"} and store._orphans == 0 and store.used == 50


def test_a_thread_that_cannot_start_leaves_nothing_reserved(monkeypatch) -> None:
    from core.subtitles import store as store_mod

    store = SubtitleTrackStore(100)
    started: list[str] = []
    real = threading.Thread

    class _Failing(real):  # type: ignore[misc, valid-type]
        def start(self) -> None:
            if started:
                raise RuntimeError("can't start new thread")
            started.append(self.name)
            super().start()

    monkeypatch.setattr(store_mod.threading, "Thread", _Failing)
    with pytest.raises(RuntimeError):
        store.get_pair(TrackRequest("a", _reader(30), 30), TrackRequest("b", _reader(30), 30))
    monkeypatch.setattr(store_mod.threading, "Thread", real)
    _until(lambda: store._orphans == 0)
    assert store.used == 0 and store.cached() == {} and not store._loads
    assert store.get(TrackRequest("b", _reader(30), 30)) == 30


def test_a_season_of_episodes_and_concurrent_reads_stay_under_the_ceiling() -> None:
    store = SubtitleTrackStore(512 * MIB)
    for episode in range(10):  # saison : un épisode après l'autre, les plus anciens sortent
        store.get(TrackRequest(("episode", episode), _reader(120 * MIB), 100 * MIB))
    assert store.ceiling.high_water <= store.limit and store.used <= store.limit and len(store.cached()) == 4
    errors: list[BaseException] = []

    served: list[object] = []

    def read(load: TrackLoad) -> int:  # charges gardées et temporaire de décodage sous le même plafond
        for _ in range(9):
            load.grow(10 * MIB)
            with load.budget.reserve(20 * MIB):
                time.sleep(0.001)
        return 90 * MIB

    def ask(rank: int) -> None:
        try:
            served.append(store.get(TrackRequest(("concurrent", rank), read, 50 * MIB)))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=ask, args=(rank,)) for rank in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert not any(thread.is_alive() for thread in threads) and len(served) + len(errors) == 8 and served
    assert store.ceiling.high_water <= store.limit and store.used <= store.limit
    assert all(isinstance(error, (StoreRefused, BudgetExceeded)) for error in errors), errors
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


class _Blob:
    """Données accumulées par une lecture (référence faible possible)."""


def test_a_refused_reading_releases_what_it_had_accumulated() -> None:
    store = SubtitleTrackStore(100)
    refs: list[weakref.ref] = []

    def read(load: TrackLoad) -> object:
        accumulated = _Blob()
        refs.append(weakref.ref(accumulated))
        load.grow(10)
        raise StoreRefused("Sous-titres : plafond de mémoire atteint pendant la lecture.")

    with pytest.raises(StoreRefused) as caught:
        store.get(TrackRequest("a", read, 10))
    kept = caught.value  # le demandeur garde l'exception
    gc.collect()
    assert refs[0]() is None and kept.__cause__ is None and kept.__context__ is None and store.used == 0


def test_waiting_admissions_do_not_wake_each_other(monkeypatch) -> None:
    store = SubtitleTrackStore(100)
    store.get(TrackRequest("a", _reader(30), 30), pin=True)
    started, release = threading.Event(), threading.Event()
    blocker = threading.Thread(target=lambda: store.get(TrackRequest("c", _reader(60, started=started,
                                                                                      release=release), 60)))
    blocker.start()
    assert started.wait(5)
    attempts: list[int] = []
    hold = store.ceiling.hold

    def counted(size: int) -> bool:
        attempts.append(size)
        return hold(size)

    monkeypatch.setattr(store.ceiling, "hold", counted)
    results: list[object] = []
    pairs = [threading.Thread(target=lambda key=key: results.append(store.get_pair(
        TrackRequest("a", _reader(30), 30), TrackRequest(key, _reader(30), 30)))) for key in ("b", "d")]
    for thread in pairs:
        thread.start()
    time.sleep(0.5)
    assert len(attempts) < 30  # attente rythmée par l'horloge, jamais par les retenues provisoires de l'autre
    release.set()
    for thread in (blocker, *pairs):
        thread.join(5)
    assert len(results) == 2


def test_a_cancellation_already_set_serves_nothing_and_pins_nothing() -> None:
    store = SubtitleTrackStore(100)
    for key in ("a", "b"):
        store.get(TrackRequest(key, _reader(20), 20))
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(SubtitleSyncError, match="annulée"):
        store.get_pair(TrackRequest("a", _reader(20), 20), TrackRequest("b", _reader(20), 20), pin=True,
                       cancel_event=cancel)
    assert store.cached() == {"a": (20, 0), "b": (20, 0)}
    assert all(entry.holds == 0 for entry in store._entries.values())


def test_an_admission_made_impossible_by_pinned_tracks_is_refused_at_once() -> None:
    store = SubtitleTrackStore(100)
    store.get(TrackRequest("x", _reader(80), 80), pin=True)
    started, release = threading.Event(), threading.Event()
    blocker = threading.Thread(target=lambda: store.get(TrackRequest("c", _reader(10, started=started,
                                                                                      release=release), 10)))
    blocker.start()
    assert started.wait(5)
    begun = time.monotonic()
    with pytest.raises(StoreRefused, match="pistes affichées"):
        store.get_pair(TrackRequest("a", _reader(15), 15), TrackRequest("b", _reader(15), 15))
    assert time.monotonic() - begun < 0.5  # C, même rendue, ne ferait pas de place : aucune attente
    release.set()
    blocker.join(5)
    assert store.cached()["x"] == (80, 1)


def test_a_temporary_debit_of_a_joined_reading_makes_the_admission_wait() -> None:
    store = SubtitleTrackStore(100)
    store.get(TrackRequest("x", _reader(20), 20), pin=True)
    started, release = threading.Event(), threading.Event()

    def reading(load: TrackLoad) -> int:
        load.grow(45)
        load.grow_temporary(12)  # copie de conversion
        started.set()
        release.wait(5)
        load.grow_temporary(-12)
        return 45

    results: list[object] = []
    first = threading.Thread(target=lambda: results.append(store.get(TrackRequest("a", reading, 45))))
    first.start()
    assert started.wait(5)
    pair = threading.Thread(target=lambda: results.append(store.get_pair(
        TrackRequest("a", reading, 45), TrackRequest("b", _reader(25), 25))))
    pair.start()
    time.sleep(0.3)
    assert pair.is_alive()  # ni refus immédiat (estimation : 20 + 45 + 25), ni service : attente
    release.set()
    for thread in (first, pair):
        thread.join(5)
    assert sorted(map(str, results)) == ["(45, 25)", "45"] and store.used == 90


def test_a_joined_reading_already_too_large_refuses_the_pair_at_once() -> None:
    store = SubtitleTrackStore(100)
    store.get(TrackRequest("x", _reader(20), 20), pin=True)
    started, release = threading.Event(), threading.Event()

    def reading(load: TrackLoad) -> int:  # sans statistiques : réservation nulle, 70 déjà gardés
        load.grow(70)
        started.set()
        release.wait(5)
        return 70

    first = threading.Thread(target=lambda: store.get(TrackRequest("a", reading)))
    first.start()
    assert started.wait(5)
    begun = time.monotonic()
    with pytest.raises(StoreRefused):
        store.get_pair(TrackRequest("a", reading), TrackRequest("b", _reader(25), 25))
    assert time.monotonic() - begun < 0.5
    release.set()
    first.join(5)


def test_a_refused_admission_does_not_keep_an_evicted_track_alive() -> None:
    store = SubtitleTrackStore(512)
    refs: list[weakref.ref] = []

    def read_a(load: TrackLoad) -> object:
        value = _Blob()
        refs.append(weakref.ref(value))
        load.grow(400)
        return value

    store.get(TrackRequest("a", read_a, 400))
    with pytest.raises(StoreRefused, match="ensemble") as caught:  # A examinée en dernier
        store.get_pair(TrackRequest("b", _reader(150), 150, at_least=True), TrackRequest("a", read_a, 400))
    kept = caught.value  # le demandeur garde l'exception
    store.get(TrackRequest("c", _reader(400), 400))  # A évincée
    gc.collect()
    assert "a" not in store.cached() and refs[0]() is None and kept is not None
