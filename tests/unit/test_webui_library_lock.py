"""The advisory "the library is being walked or moved" lock, on its own
- the routes that use it are covered in test_webui_admin_pipeline.py,
test_webui_admin_packs.py and test_webui_admin_merge.py."""

from __future__ import annotations

import threading
import time

from omnichest3d.execution.move_packs import Progress
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.library_lock import GivesWay, LibraryLock


def test_a_free_lock_can_be_taken():
    lock = LibraryLock()
    assert lock.holder is None
    assert lock.take(lib_lock.RUN) is None
    assert lock.holder == lib_lock.RUN


def test_taking_a_held_lock_names_what_holds_it():
    """The whole reason take() answers with a string rather than False:
    the refusal sentence has to say whose click is in the way, and
    reading `holder` afterwards is a second, racy look."""
    lock = LibraryLock()
    lock.take(lib_lock.RUN)

    assert lock.take(lib_lock.MERGE) == lib_lock.RUN
    # And the refused caller did not become the holder.
    assert lock.holder == lib_lock.RUN


def test_release_frees_it_for_the_next_caller():
    lock = LibraryLock()
    lock.take(lib_lock.RUN)
    lock.release(lib_lock.RUN)

    assert lock.holder is None
    assert lock.take(lib_lock.MERGE) is None


def test_release_is_idempotent():
    """A route releases on paths where the worker may already have done
    it. That must be a no-op, not a way to turn a handled refusal into a
    500."""
    lock = LibraryLock()
    lock.release(lib_lock.RUN)
    lock.take(lib_lock.RUN)
    lock.release(lib_lock.RUN)
    lock.release(lib_lock.RUN)

    assert lock.holder is None


def test_a_lock_taken_in_one_thread_is_released_by_another():
    """The property a threading.RLock does not have, and the reason this
    class exists: the ROUTE takes it so a refusal can still be an HTTP
    response, and the WORKER THREAD gives it back when the job ends."""
    lock = LibraryLock()
    assert lock.take(lib_lock.RUN) is None

    released = threading.Event()

    def worker() -> None:
        lock.release(lib_lock.RUN)
        released.set()

    threading.Thread(target=worker).start()
    assert released.wait(5)
    assert lock.holder is None


def test_held_by_yields_none_when_it_took_the_lock_and_frees_it_after():
    lock = LibraryLock()
    with lock.held_by(lib_lock.MERGE) as blocked_by:
        assert blocked_by is None
        assert lock.holder == lib_lock.MERGE
    assert lock.holder is None


def test_held_by_yields_the_blocker_and_does_not_release_it():
    """The refused branch must not free a lock it never took - that would
    be one request handing another request's lock away."""
    lock = LibraryLock()
    lock.take(lib_lock.RUN)

    with lock.held_by(lib_lock.RENAME) as blocked_by:
        assert blocked_by == lib_lock.RUN

    assert lock.holder == lib_lock.RUN


def test_held_by_releases_even_when_the_body_raises():
    lock = LibraryLock()
    try:
        with lock.held_by(lib_lock.DELETE) as blocked_by:
            assert blocked_by is None
            raise RuntimeError("the move failed")
    except RuntimeError:
        pass
    assert lock.holder is None


def test_only_one_of_many_threads_gets_it():
    """Non-blocking, so the losers must be refused rather than queued."""
    lock = LibraryLock()
    start = threading.Barrier(8)
    winners: list[str | None] = []
    guard = threading.Lock()

    def contend() -> None:
        start.wait(5)
        answer = lock.take(lib_lock.RUN)
        with guard:
            winners.append(answer)

    threads = [threading.Thread(target=contend) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)

    assert winners.count(None) == 1
    assert all(answer == lib_lock.RUN for answer in winners if answer is not None)


def test_the_refusal_sentence_names_the_holder_and_says_nothing_changed():
    message = lib_lock.busy_message(lib_lock.RUN)

    assert "a run" in message
    assert "nothing was changed" in message.lower()


def test_alone_means_no_holder_and_no_reader():
    """A category's rename, both ways round."""
    lock = LibraryLock()
    lock.take(lib_lock.RENAME, 1)
    assert lock.take_alone(lib_lock.CATEGORY_RENAME) == lib_lock.RENAME
    lock.release(lib_lock.RENAME, 1)
    assert lock.start_reading("a pre-check") is None
    assert lock.in_use == "a pre-check"
    assert lock.take_alone(lib_lock.CATEGORY_RENAME) == "a pre-check"
    assert lock.alone is None
    lock.stop_reading("a pre-check")

    assert lock.take_alone(lib_lock.CATEGORY_RENAME) is None
    assert lock.alone == lock.in_use == lib_lock.CATEGORY_RENAME
    assert lock.start_reading("a pre-check") == lib_lock.CATEGORY_RENAME
    assert lock.take(lib_lock.RENAME, 1) == lib_lock.CATEGORY_RENAME
    lock.release(lib_lock.CATEGORY_RENAME)
    assert lock.alone is None and lock.in_use is None


def test_readers_and_holders_do_not_ask_about_each_other():
    lock = LibraryLock()
    assert lock.start_reading("a pre-check") is None
    assert lock.start_reading("a pre-check") is None
    assert lock.take(lib_lock.RUN) is None
    assert lock.start_reading("the print archive's scan") is None
    # Two readings of one name are two.
    lock.stop_reading("a pre-check")
    lock.release(lib_lock.RUN)
    assert lock.take_alone(lib_lock.CATEGORY_RENAME) == "a pre-check"


# --- a look gives way ---


def _in_a_thread(work):
    """`work`'s answer, from a thread of its own, for a press that waits."""
    answer: list = []
    thread = threading.Thread(target=lambda: answer.append(work()), daemon=True)
    thread.start()
    return thread, answer


def _until(said, seconds=5.0):
    deadline = time.monotonic() + seconds
    while not said():
        assert time.monotonic() < deadline, "it never came"
        time.sleep(0.005)


def _way(lock, folder_id=1, **kwargs):
    return GivesWay(lock, folder_id, stop=kwargs.pop("stop", threading.Event()), **kwargs)


def test_a_press_waits_for_a_looks_turn_and_goes_before_the_next():
    lock = LibraryLock()
    way = _way(lock)
    before = way.mark()
    with way.turn() as mine:
        assert mine
        thread, answer = _in_a_thread(lambda: lock.take(lib_lock.RENAME, 1))
        assert way.wanted.wait(5)  # the look is told, and lets go
        assert answer == [] and not way.changed_since(before)
    thread.join(5)
    assert answer == [None]  # not refused

    next_turn, turns = _in_a_thread(lambda: _one_turn(way))
    _until(lambda: way.waits_for == lib_lock.RENAME)  # what the top bar says
    assert turns == []
    lock.release(lib_lock.RENAME, 1)
    next_turn.join(5)
    assert turns == [True] and way.waits_for is None
    assert way.changed_since(before)


def _one_turn(way):
    with way.turn() as mine:
        return mine


def test_a_look_never_shows_as_holding_or_reading_a_library():
    """Nothing is greyed out for it, and no sentence names it."""
    lock = LibraryLock()
    way = _way(lock)
    for turn in (way.turn, way.reading):
        with turn():
            assert (lock.holder, lock.holders(), lock.in_use, lock.alone) == (None, [], None, None)


def test_a_look_of_one_library_keeps_nobody_from_another():
    lock = LibraryLock()
    way = _way(lock, 1)
    with way.turn():
        assert lock.take(lib_lock.RENAME, 2) is None
        assert not way.wanted.is_set()
    before = way.mark()
    lock.release(lib_lock.RENAME, 2)
    assert not way.changed_since(before)


def test_a_press_is_refused_by_a_holder_whatever_a_look_does():
    lock = LibraryLock()
    way = _way(lock, 1)
    assert lock.take(lib_lock.RUN, 2) is None
    with way.turn():
        assert lock.take(lib_lock.MERGE) == lib_lock.RUN  # at once, with no word to the look
        assert not way.wanted.is_set()


def test_a_turn_that_does_not_end_refuses_the_press_by_its_name(monkeypatch):
    monkeypatch.setattr(lib_lock, "GIVES_WAY_WITHIN", 0.05)
    lock = LibraryLock()
    way = _way(lock)
    with way.turn():
        assert lock.take(lib_lock.RENAME, 1) == lib_lock.LOOK
    assert lock.holders() == []
    assert _one_turn(way) is True  # and the look is not held back by it


def test_what_only_reads_is_waited_for_by_what_needs_the_collection_alone():
    lock = LibraryLock()
    way = _way(lock)
    with way.reading() as halt:
        assert lock.take(lib_lock.RENAME, 1) is None  # a mover goes ahead, as beside a refresh's last stages
        lock.release(lib_lock.RENAME, 1)
        assert not halt.is_set()
        thread, answer = _in_a_thread(lambda: lock.take_alone(lib_lock.CATEGORY_RENAME))
        _until(halt.is_set)
        assert answer == []
    thread.join(5)
    assert answer == [None]


def test_a_stop_ends_a_look_that_waits():
    lock = LibraryLock()
    stop = threading.Event()
    way = _way(lock, stop=stop)
    lock.take(lib_lock.RUN)
    thread, turns = _in_a_thread(lambda: _one_turn(way))
    _until(lambda: way.waits_for == lib_lock.RUN)
    stop.set()
    thread.join(5)
    assert turns == [False]


def test_a_look_ends_once_its_library_is_not_its_own():
    """Refreshed, forgotten or taken off the list meanwhile: asked when
    something else has had the library, and while it waits, and never
    otherwise."""
    lock = LibraryLock()
    asked = []
    stop = threading.Event()
    way = _way(lock, stop=stop, still=lambda: asked.append(1) or len(asked) < 2)
    for _ in range(3):
        assert _one_turn(way) is True
    assert asked == []
    for expected in (True, False):
        lock.take(lib_lock.FORGET, 1)
        lock.release(lib_lock.FORGET, 1)
        assert _one_turn(way) is expected
    assert stop.is_set()


def test_a_look_waits_for_what_holds_no_library_too():
    lock = LibraryLock()
    busy = ["downloads being prepared"]
    way = _way(lock, also=lambda: busy[0] if busy else None)
    thread, turns = _in_a_thread(lambda: _one_turn(way))
    _until(lambda: way.waits_for == "downloads being prepared")
    assert turns == []
    busy.clear()
    thread.join(5)
    assert turns == [True]


def test_a_copy_of_the_database_begins_once_no_look_writes():
    lock = LibraryLock()
    copying = threading.Event()
    way = _way(lock, also=lambda: "the database being copied" if copying.is_set() else None)
    for turn in (way.turn, way.reading):
        with turn():
            copying.set()
            thread, _answer = _in_a_thread(lock.no_turns_left)
            time.sleep(0.05)
            assert thread.is_alive()
        thread.join(5)
        assert not thread.is_alive()
        copying.clear()


def test_a_restart_takes_the_collection_from_a_look_as_from_the_import():
    lock = LibraryLock()
    way = _way(lock)
    with way.turn():
        thread, answer = _in_a_thread(lambda: lock.take_over(lib_lock.RESTART, from_holders=(lib_lock.IMPORT,)))
        assert way.wanted.wait(5)
    thread.join(5)
    assert answer == [None]


def test_a_look_waits_for_a_press_that_waits_though_nothing_holds_the_library():
    """Else a look, whose turns follow at once on each other, would win
    every time."""
    lock = LibraryLock()
    way, reader = _way(lock), _way(lock)
    with reader.reading():
        press, answer = _in_a_thread(lambda: lock.take_alone(lib_lock.CATEGORY_RENAME))
        assert reader.wanted.wait(5)
        look, turns = _in_a_thread(lambda: _one_turn(way))
        _until(lambda: way.waits_for is not None)
        assert (answer, turns) == ([], [])
    press.join(5)
    assert answer == [None] and turns == []
    lock.release(lib_lock.CATEGORY_RENAME)
    look.join(5)
    assert turns == [True]


def test_what_held_the_library_as_a_look_began_has_changed_it():
    """The look's lists were made while a run was still filing: the run's
    letting go tells it to ask again."""
    lock = LibraryLock()
    lock.take(lib_lock.RUN)
    way = _way(lock)
    before = way.mark()
    lock.release(lib_lock.RUN)
    assert way.changed_since(before)


def test_a_copy_that_begins_as_a_turn_is_given_goes_first():
    """Asked once more with the turn in hand: a copy that looked for turns
    in between found none."""
    lock = LibraryLock()
    asked = []

    def also():
        asked.append(1)
        return "the database being copied" if 2 <= len(asked) <= 3 else None

    assert _one_turn(_way(lock, also=also)) is True
    assert len(asked) == 5


def test_a_turn_in_the_middle_of_a_reading_gives_way_with_it():
    """A check reads, and takes the library for a pack it reads again. What
    waits for the reading to end would wait for a turn that waits for it."""
    lock = LibraryLock()
    copying = []
    way = _way(lock, also=lambda: copying[0] if copying else None)
    with way.reading():
        assert _one_turn(way) is True
        press, answer = _in_a_thread(lambda: lock.take_alone(lib_lock.CATEGORY_RENAME))
        _until(lambda: lock._awaited)
        began = time.monotonic()
        assert _one_turn(way) is False
        assert time.monotonic() - began < 3 and answer == []
    press.join(5)
    assert answer == [None]
    lock.release(lib_lock.CATEGORY_RENAME)
    with way.reading():
        copying.append("the database being copied")
        assert _one_turn(way) is False
    copying.clear()
    assert _one_turn(way) is True


# --- a pack moved to another library ---


def test_a_pack_being_moved_is_refused_to_what_names_it_and_to_nothing_else():
    lock = LibraryLock()
    with lock.claim(7):
        assert lock.take(lib_lock.RENAME, 1, packs=(7,)) == lib_lock.MOVED_PACK
        with lock.held_by(lib_lock.MERGE, 1, packs=[3, 7]) as blocked_by:
            assert blocked_by == lib_lock.MOVED_PACK
        # Another pack of the same library, and a whole library.
        for packs in ((8,), ()):
            assert lock.take(lib_lock.RENAME, 1, packs=packs) is None
            lock.release(lib_lock.RENAME, 1)
    assert lock.take(lib_lock.RENAME, 1, packs=(7,)) is None


def test_a_move_waits_for_both_libraries_and_says_for_what():
    lock, stop, said = LibraryLock(), threading.Event(), []
    assert lock.take(lib_lock.DELETE, 2) is None

    thread, answer = _in_a_thread(lambda: lock.take_when_free(lib_lock.MOVED_PACK, (1, 2), stop, said.append))
    _until(lambda: said)
    # What it waits for keeps nobody from the other library.
    assert lock.take(lib_lock.RENAME, 1) is None
    lock.release(lib_lock.RENAME, 1)
    lock.release(lib_lock.DELETE, 2)
    thread.join(5)

    assert answer == [True] and said[0] == lib_lock.DELETE and said[-1] is None
    assert [lock.take(lib_lock.RENAME, folder) for folder in (1, 2)] == [lib_lock.MOVED_PACK] * 2
    assert lock.take(lib_lock.RENAME, 3) is None


def test_a_stop_ends_the_wait_with_nothing_held():
    lock, stop, said = LibraryLock(), threading.Event(), []
    lock.take(lib_lock.DELETE, 2)
    thread, answer = _in_a_thread(lambda: lock.take_when_free(lib_lock.MOVED_PACK, (1, 2), stop, said.append))
    _until(lambda: said)
    stop.set()
    thread.join(5)
    assert answer == [False] and lock.take(lib_lock.RENAME, 1) is None


def test_a_pack_changes_places_after_the_copy_of_the_database_with_its_pictures():
    lock, stop, busy = LibraryLock(), threading.Event(), ["the database being backed up"]
    progress = Progress(1)
    hold = lib_lock.MovesPacks(lock, progress, also=lambda: busy[0] if busy else None)
    held = []

    def moves():
        with hold.pack(7), hold.libraries((1, 1, 2), stop) as has:
            held.append((has, lock.take(lib_lock.RENAME, 2), lock.take(lib_lock.RENAME, 3, packs=(7,))))

    thread, _answer = _in_a_thread(moves)
    _until(lambda: progress.waits_for == "the database being backed up")
    busy.clear()
    thread.join(5)
    assert held == [(True, lib_lock.MOVED_PACK, lib_lock.MOVED_PACK)] and progress.waits_for is None
    assert lock.take(lib_lock.RENAME) is None


def test_a_restart_takes_the_collection_from_a_pack_that_changes_places():
    lock = LibraryLock()
    lock.take_when_free(lib_lock.MOVED_PACK, (1, 2), threading.Event(), lambda what: None)
    assert lock.take_over(lib_lock.RESTART, from_holders=(lib_lock.IMPORT, lib_lock.MOVED_PACK)) is None
    lock.release(lib_lock.MOVED_PACK, 1)
    assert lock.take(lib_lock.RENAME, 1) == lib_lock.RESTART
