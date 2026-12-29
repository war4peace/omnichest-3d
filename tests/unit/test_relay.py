"""The helper relay's in-memory core, webui/relay.py (architecture.md, "The
helper relay"), without HTTP. Time is a fake clock wherever expiry is
concerned; only the waits themselves run on a real event loop, with their
timeouts shrunk."""

import asyncio
import threading
import time

import pytest

from omnichest3d.webui import relay as relay_mod
from omnichest3d.webui.relay import HelperState, Identity, Relay, RelayRefused, Slicer

PRUSA = Slicer("prusaslicer", "PrusaSlicer", "2.9.6", ("fdm",), frozenset({"stl", "3mf"}))
STATE = HelperState(
    version="1.0.0",
    platform="windows",
    kinds=frozenset({"open", "identify"}),
    slicers=(PRUSA,),
    library_roots=("/library",),
)
DESKTOP = Identity(computer_id=1, user_id=10, name="DESKTOP-PC")
LAPTOP = Identity(computer_id=2, user_id=10, name="Laptop")
SOMEONE_ELSES = Identity(computer_id=3, user_id=20, name="Family PC")
OWN = {1: "DESKTOP-PC", 2: "Laptop"}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def relay(clock):
    return Relay(clock=clock)


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(relay_mod, "WAIT_SECONDS", 0.05)
    monkeypatch.setattr(relay_mod, "TICK_SECONDS", 0.01)


async def _keep_going():
    return None


def _online(relay, identity, address="192.0.2.10", state=STATE):
    """A wait that starts and ends at once, leaving the computer online
    for the grace period."""

    async def go():
        async with relay.waiting(identity, address, state):
            pass

    asyncio.run(go())


def _enqueue(relay, identity=DESKTOP, kind="open", **payload):
    return relay.enqueue(
        kind=kind,
        user_id=identity.user_id,
        computer_id=identity.computer_id,
        payload=payload or {"slicer": "prusaslicer"},
        requested_by="owner",
        slicer_name="PrusaSlicer",
        model_name="Base 2.stl",
    )


# --- handing requests over --------------------------------------------


def test_a_queued_request_is_handed_over_at_once(relay):
    _online(relay, DESKTOP)
    queued = _enqueue(relay, slicer="prusaslicer", path=["Anime", "Base 2.stl"])
    assert queued.status == relay_mod.QUEUED
    assert queued.pending

    async def go():
        async with relay.waiting(DESKTOP, "192.0.2.10", STATE) as waiter:
            outcome = await relay.wait_for_work(DESKTOP.computer_id, waiter, _keep_going)
            return outcome, relay.take(DESKTOP.computer_id)

    outcome, taken = asyncio.run(go())
    assert outcome == relay_mod.HAS_WORK
    assert len(taken) == 1
    payload = taken[0]
    assert payload["id"] == queued.id
    assert payload["kind"] == "open"
    assert payload["slicer"] == "prusaslicer"
    assert payload["path"] == ["Anime", "Base 2.stl"]
    assert payload["requested_by"] == "owner"
    assert payload["requested_at"].endswith("+00:00")
    assert relay.status(queued.id, DESKTOP.user_id).status == relay_mod.SENT


def test_a_wait_with_nothing_to_do_ends_empty(relay, quick):
    async def go():
        async with relay.waiting(DESKTOP, "192.0.2.10", STATE) as waiter:
            return await relay.wait_for_work(DESKTOP.computer_id, waiter, _keep_going)

    assert asyncio.run(go()) == relay_mod.ENDED_TIMEOUT
    assert relay.take(DESKTOP.computer_id) == []


def test_a_request_queued_from_another_thread_wakes_the_wait(relay, monkeypatch):
    # Ticks far longer than the test, so only the wake-up can end it early.
    monkeypatch.setattr(relay_mod, "WAIT_SECONDS", 10.0)
    monkeypatch.setattr(relay_mod, "TICK_SECONDS", 10.0)

    async def go():
        async with relay.waiting(DESKTOP, "192.0.2.10", STATE) as waiter:
            started = time.monotonic()
            threading.Timer(0.1, lambda: _enqueue(relay)).start()
            outcome = await relay.wait_for_work(DESKTOP.computer_id, waiter, _keep_going)
            return outcome, time.monotonic() - started

    outcome, waited = asyncio.run(go())
    assert outcome == relay_mod.HAS_WORK
    assert waited < 2.0


def test_one_request_goes_to_one_waiter(relay):
    async def go():
        async with relay.waiting(DESKTOP, "192.0.2.10", STATE), relay.waiting(DESKTOP, "192.0.2.10", STATE):
            _enqueue(relay)
            return relay.take(DESKTOP.computer_id), relay.take(DESKTOP.computer_id)

    first, second = asyncio.run(go())
    assert len(first) == 1
    assert second == []


def test_a_wait_over_the_cap_ends_the_oldest(relay, monkeypatch):
    monkeypatch.setattr(relay_mod, "MAX_WAITS_PER_COMPUTER", 2)

    async def go():
        async with relay.waiting(DESKTOP, "192.0.2.10", STATE) as oldest:
            async with relay.waiting(DESKTOP, "192.0.2.10", STATE) as middle:
                async with relay.waiting(DESKTOP, "192.0.2.10", STATE) as newest:
                    ended = await relay.wait_for_work(DESKTOP.computer_id, oldest, _keep_going)
                    return ended, middle.ended, newest.ended

    assert asyncio.run(go()) == (relay_mod.ENDED_REPLACED, None, None)


def test_a_wake_up_for_a_closed_loop_is_ignored(relay):
    _online(relay, DESKTOP)
    closed = asyncio.new_event_loop()
    closed.close()
    relay._links[DESKTOP.computer_id].waiters.append(relay_mod.Waiter(closed, asyncio.Event()))
    assert _enqueue(relay).status == relay_mod.QUEUED


def test_a_stop_ends_the_wait(relay):
    async def stopping():
        return relay_mod.ENDED_STOPPING

    async def go():
        async with relay.waiting(DESKTOP, "192.0.2.10", STATE) as waiter:
            return await relay.wait_for_work(DESKTOP.computer_id, waiter, stopping)

    assert asyncio.run(go()) == relay_mod.ENDED_STOPPING


def test_work_beats_a_stop(relay):
    """A request already waiting is handed over rather than left to expire
    behind a restart."""

    async def stopping():
        return relay_mod.ENDED_STOPPING

    _online(relay, DESKTOP)
    _enqueue(relay)

    async def go():
        async with relay.waiting(DESKTOP, "192.0.2.10", STATE) as waiter:
            return await relay.wait_for_work(DESKTOP.computer_id, waiter, stopping)

    assert asyncio.run(go()) == relay_mod.HAS_WORK


def test_forget_ends_the_wait_and_withdraws_the_requests(relay):
    _online(relay, DESKTOP)
    sent = _enqueue(relay)
    relay.take(DESKTOP.computer_id)
    queued = _enqueue(relay)

    async def go():
        async with relay.waiting(DESKTOP, "192.0.2.10", STATE) as waiter:
            relay.forget(DESKTOP.computer_id)
            return await relay.wait_for_work(DESKTOP.computer_id, waiter, _keep_going)

    assert asyncio.run(go()) == relay_mod.ENDED_FORGOTTEN
    assert relay.link(DESKTOP.computer_id) is None
    assert relay.status(sent.id, DESKTOP.user_id).status == relay_mod.WITHDRAWN
    assert relay.status(queued.id, DESKTOP.user_id).status == relay_mod.WITHDRAWN
    assert relay.report_result(DESKTOP.computer_id, sent.id, True, None, None) == "unknown"


# --- expiry ------------------------------------------------------------


def test_a_request_nobody_picks_up_expires(relay, clock):
    _online(relay, DESKTOP)
    queued = _enqueue(relay)
    clock.advance(relay_mod.DELIVERY_TIMEOUT_SECONDS + 1)
    assert relay.status(queued.id, DESKTOP.user_id).status == relay_mod.EXPIRED
    assert relay.take(DESKTOP.computer_id) == []


def test_a_request_without_an_answer_is_unanswered_until_a_late_answer(relay, clock):
    _online(relay, DESKTOP)
    queued = _enqueue(relay)
    relay.take(DESKTOP.computer_id)
    clock.advance(relay_mod.RESULT_TIMEOUT_SECONDS + 1)
    view = relay.status(queued.id, DESKTOP.user_id)
    assert view.status == relay_mod.UNANSWERED
    assert not view.pending

    assert relay.report_result(DESKTOP.computer_id, queued.id, True, None, None) == "ok"
    assert relay.status(queued.id, DESKTOP.user_id).status == relay_mod.DONE


def test_finished_requests_are_dropped_after_a_while(relay, clock):
    _online(relay, DESKTOP)
    queued = _enqueue(relay)
    relay.take(DESKTOP.computer_id)
    relay.report_result(DESKTOP.computer_id, queued.id, True, None, None)
    clock.advance(relay_mod.KEEP_FINISHED_SECONDS - 1)
    assert relay.status(queued.id, DESKTOP.user_id) is not None
    clock.advance(2)
    assert relay.status(queued.id, DESKTOP.user_id) is None


def test_a_computer_is_online_while_it_waits_and_for_a_grace_period(relay, clock):
    assert relay.link(DESKTOP.computer_id) is None

    async def during():
        async with relay.waiting(DESKTOP, "::ffff:192.0.2.10", STATE):
            clock.advance(relay_mod.ONLINE_GRACE_SECONDS * 5)
            return relay.link(DESKTOP.computer_id)

    held = asyncio.run(during())
    assert held.online
    assert held.address == "192.0.2.10"
    assert held.state.slicer("prusaslicer") == PRUSA
    assert held.state.slicer("cura") is None

    clock.advance(relay_mod.ONLINE_GRACE_SECONDS - 1)
    assert relay.link(DESKTOP.computer_id).online
    clock.advance(2)
    assert not relay.link(DESKTOP.computer_id).online
    with pytest.raises(RelayRefused) as refused:
        _enqueue(relay)
    assert refused.value.reason == RelayRefused.OFFLINE

    clock.advance(relay_mod.KEEP_FINISHED_SECONDS)
    assert relay.link(DESKTOP.computer_id) is None


# --- results -----------------------------------------------------------


def test_results_are_taken_once_and_only_from_their_computer(relay):
    _online(relay, DESKTOP)
    _online(relay, LAPTOP)
    queued = _enqueue(relay)
    assert relay.report_result(DESKTOP.computer_id, queued.id, True, None, None) == "unknown", "never handed over"
    relay.take(DESKTOP.computer_id)
    assert relay.report_result(LAPTOP.computer_id, queued.id, True, None, None) == "unknown"
    assert relay.report_result(DESKTOP.computer_id, "no-such-id", True, None, None) == "unknown"

    assert relay.report_result(DESKTOP.computer_id, queued.id, False, None, r"\\tower\x.stl") == "ok"
    view = relay.status(queued.id, DESKTOP.user_id)
    assert view.status == relay_mod.FAILED
    assert view.error == "other"
    assert view.detail == r"\\tower\x.stl"
    assert relay.report_result(DESKTOP.computer_id, queued.id, True, None, None) == "already"


def test_a_status_is_only_for_its_own_user(relay):
    _online(relay, DESKTOP)
    queued = _enqueue(relay)
    assert relay.status(queued.id, DESKTOP.user_id).computer_name == "DESKTOP-PC"
    assert relay.status(queued.id, SOMEONE_ELSES.user_id) is None


# --- refusals ----------------------------------------------------------


def test_a_request_needs_an_online_computer_of_ones_own(relay):
    with pytest.raises(RelayRefused) as refused:
        _enqueue(relay)
    assert refused.value.reason == RelayRefused.OFFLINE

    _online(relay, SOMEONE_ELSES)
    with pytest.raises(RelayRefused) as refused:
        relay.enqueue(
            kind="open", user_id=DESKTOP.user_id, computer_id=SOMEONE_ELSES.computer_id, payload={}, requested_by="x"
        )
    assert refused.value.reason == RelayRefused.NOT_YOURS


def test_only_kinds_the_helper_declared_are_queued(relay):
    _online(relay, DESKTOP, state=HelperState(kinds=frozenset({"identify"})))
    assert _enqueue(relay, kind="identify").kind == "identify"
    with pytest.raises(RelayRefused) as refused:
        _enqueue(relay, kind="open")
    assert refused.value.reason == RelayRefused.KIND


def test_a_helper_from_before_open_folder_is_never_handed_one(relay):
    """An old helper declares open and identify only, and would answer an
    open_folder with "unsupported" at best."""
    assert relay_mod.KIND_OPEN_FOLDER in relay_mod.KINDS
    _online(relay, DESKTOP)
    with pytest.raises(RelayRefused) as refused:
        _enqueue(relay, kind=relay_mod.KIND_OPEN_FOLDER)
    assert refused.value.reason == RelayRefused.KIND

    _online(relay, DESKTOP, state=HelperState(kinds=frozenset({"open", "identify", "open_folder"})))
    assert _enqueue(relay, kind=relay_mod.KIND_OPEN_FOLDER).kind == "open_folder"


def test_a_helper_from_before_open_models_is_never_handed_one(relay):
    """A helper built before the selection declares open, identify and
    open_folder - and would read a list of models as none."""
    assert relay_mod.KIND_OPEN_MODELS in relay_mod.KINDS
    _online(relay, DESKTOP, state=HelperState(kinds=frozenset({"open", "identify", "open_folder"})))
    with pytest.raises(RelayRefused) as refused:
        _enqueue(relay, kind=relay_mod.KIND_OPEN_MODELS)
    assert refused.value.reason == RelayRefused.KIND

    _online(relay, DESKTOP, state=HelperState(kinds=frozenset({"open", "identify", "open_folder", "open_models"})))
    assert _enqueue(relay, kind=relay_mod.KIND_OPEN_MODELS).kind == "open_models"


def test_the_queue_and_the_server_have_caps(relay, monkeypatch):
    monkeypatch.setattr(relay_mod, "MAX_QUEUED_PER_COMPUTER", 2)
    _online(relay, DESKTOP)
    _enqueue(relay)
    _enqueue(relay)
    with pytest.raises(RelayRefused) as refused:
        _enqueue(relay)
    assert refused.value.reason == RelayRefused.QUEUE_FULL

    monkeypatch.setattr(relay_mod, "MAX_REQUESTS", 2)
    _online(relay, LAPTOP)
    with pytest.raises(RelayRefused) as refused:
        _enqueue(relay, LAPTOP)
    assert refused.value.reason == RelayRefused.BUSY


# --- addresses and resolving -------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("192.0.2.10", "192.0.2.10"),
        ("::ffff:192.0.2.10", "192.0.2.10"),
        ("2001:db8::1", "2001:db8::1"),
        ("2001:DB8:0::1", "2001:db8::1"),
        ("testclient", "testclient"),
        ("", None),
        (None, None),
    ],
)
def test_addresses_have_one_spelling(raw, expected):
    assert relay_mod.normalize_address(raw) == expected


def test_a_browser_at_its_computers_address_is_matched(relay):
    _online(relay, DESKTOP, "192.0.2.10")
    _online(relay, LAPTOP, "192.0.2.11")
    found = relay.resolve(10, "::ffff:192.0.2.10", "auto", OWN)
    assert (found.computer_id, found.computer_name, found.reason) == (1, "DESKTOP-PC", relay_mod.BY_ADDRESS)
    assert found.link.online
    assert [c.name for c in found.candidates] == ["DESKTOP-PC", "Laptop"]


def test_a_browser_matching_nothing_gets_the_picker(relay):
    _online(relay, DESKTOP, "192.0.2.10")
    found = relay.resolve(10, "192.0.2.99", "auto", OWN)
    assert (found.computer_id, found.reason) == (None, relay_mod.NO_MATCH)
    assert [c.name for c in found.candidates] == ["DESKTOP-PC"]


def test_another_accounts_computer_is_never_a_match(relay):
    _online(relay, SOMEONE_ELSES, "192.0.2.10")
    found = relay.resolve(10, "192.0.2.10", "auto", OWN)
    assert (found.computer_id, found.reason) == (None, relay_mod.NO_MATCH)
    assert found.candidates == ()


@pytest.mark.parametrize("other", [LAPTOP, SOMEONE_ELSES])
def test_a_shared_address_is_ambiguous_whoever_shares_it(relay, other):
    _online(relay, DESKTOP, "192.0.2.10")
    _online(relay, other, "192.0.2.10")
    found = relay.resolve(10, "192.0.2.10", "auto", OWN)
    assert (found.computer_id, found.reason) == (None, relay_mod.SHARED_ADDRESS)


def test_a_computer_no_longer_owned_is_no_candidate(relay):
    """The link outlives a revoke by up to a wait; the database's list of
    the user's computers is what counts."""
    _online(relay, DESKTOP, "192.0.2.10")
    found = relay.resolve(10, "192.0.2.10", "auto", {2: "Laptop"})
    assert (found.computer_id, found.reason) == (None, relay_mod.NO_MATCH)
    assert found.candidates == ()


def test_a_pin_beats_the_address_even_when_its_computer_is_offline(relay):
    _online(relay, DESKTOP, "192.0.2.10")
    found = relay.resolve(10, "192.0.2.10", "2", OWN)
    assert (found.computer_id, found.computer_name, found.reason) == (2, "Laptop", relay_mod.BY_PIN)
    assert found.link is None


@pytest.mark.parametrize("pin", ["3", "99", "junk", ""])
def test_a_pin_to_a_computer_not_ones_own_falls_back_to_the_address(relay, pin):
    _online(relay, DESKTOP, "192.0.2.10")
    _online(relay, SOMEONE_ELSES, "192.0.2.20")
    found = relay.resolve(10, "192.0.2.10", pin, OWN)
    assert (found.computer_id, found.reason) == (1, relay_mod.BY_ADDRESS)


def test_none_means_none(relay):
    _online(relay, DESKTOP, "192.0.2.10")
    found = relay.resolve(10, "192.0.2.10", "none", OWN)
    assert (found.computer_id, found.reason) == (None, relay_mod.NONE_CHOSEN)
    assert [c.name for c in found.candidates] == ["DESKTOP-PC"]
