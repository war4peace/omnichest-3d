"""One advisory lock over "the library is being walked or moved".

WHAT IT PROTECTS. Jobs in several slots (activity.SLOTS) and many routes
can touch the same folders of a library. Reconcile walks every pack; a
run categorizes new ones into it; the tidy-up of a cut-off run takes
them back out; and rename, merge, category change and delete each move or
remove one. Before the lock one pair of those was guarded, and only one
way round.

WHY IT IS WORTH GUARDING, given every outcome is already correct.
adopt_pack's IntegrityError handling, the movers' rollback and
reconcile's per-pack failure isolation all hold. What a race produces is
not corruption, it is FALSE EVIDENCE: reconcile's "recorded but missing
on disk" list (reported, never repaired) naming a pack that is fine,
because a mover renamed it between the walk and the check, and the
operator has no way to tell that from a pack that really is gone.

One case is sharper than that and is the reason this is a lock rather
than a note in the docs. A mover moves the folder and then updates the
row, in that order. If reconcile's iter_pack_dirs listing lands inside
that window it sees a folder no row claims, adopts it as a BRAND-NEW
pack, and the mover's own row update then collides with the row it just
made. The window is milliseconds wide, and it ends in two rows for one
folder.

WHY A HOLDER NAME AND NOT A threading.RLock. Two reasons, both load-bearing:

- An RLock may only be released by the thread that acquired it. Here the
  ROUTE takes the lock and a WORKER THREAD releases it, deliberately: a
  run that cannot have the lock must be refused before its job slot is
  claimed and before the browser is told a job started. A mutex-guarded
  flag can be handed between threads; an RLock cannot.
- The refusal has to say what is holding it. "The library is busy" is the
  message this item exists to improve on - the operator's own other click
  is the cause, and naming it is the whole answer.

ADVISORY, AND ONLY WITHIN THIS PROCESS. The CLI is a second process and
does not see this at all: `omnichest3d reconcile` typed in a terminal
while the server runs a run is exactly as unguarded as it was before.
That is a deliberate limit, not an oversight - the real guarantees are
still adopt_pack's IntegrityError handling and runner.py's
PendingRunError, and a cross-process file lock would be a different
feature with a different failure mode (a stale lock file after a kill -9
that a user then has to know how to remove).

The thumbnails take nothing. They read model files and write database rows, and
each model's large picture into its pack. A pack that moves under a render has
that model drawn again where the pack is by then, in the pass's next round.

**A category's rename or merge is exclusive**. It moves whole categories, in every
library at once, so it runs alone: not beside what moves or walks folders, which
the holds above say, nor beside what only reads them - a Prepare, a clean-up
step's look, the print archive's scan
- which no hold here ever said, since a reader and a mover had nothing
to fear from each other but a wrong report. So a reader says that it
reads (`start_reading`), and only `take_alone` asks.

**A look gives way**. It runs by itself, after a start of the server, so it may
refuse no press. It takes the library for one pack's writing at a time
(`GivesWay.turn`), and is never a holder anyone is told of: what wants the library
while a turn goes on waits for the turn's end, a moment, and then has it. A look
waits for every holder in its turn, for as long as each takes, and is told when
one has come and gone between two turns, since what it read of the library before
may no longer be so.

**A pack moved to another library is held by itself.** Its copy can take an hour,
and a move of thousands of packs a week, so the move holds neither library: it
reads, and it claims the pack in hand (`claim`), which refuses only what names that
pack to `take`. For the moment in which the pack changes places the move takes both
libraries (`take_when_free`). It is the one holder that waits for the others: it runs
by itself, and has no press to refuse.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from omnichest3d.execution.giving_way import Way
from omnichest3d.execution.move_packs import Hold, Progress

logger = logging.getLogger(__name__)

#: The longest a press waits for a look's turn to end, in seconds. A turn
#: is one pack's rows, or a cover drawn: a file being read for the content
#: index is let go of between two chunks. Past it the press is refused, as
#: for any holder: the share is not answering.
GIVES_WAY_WITHIN = 30.0

#: How often a look that waits asks whether it has been stopped.
_LOOK_SECONDS = 0.5


@dataclass(eq=False)
class _Turn:
    """What a look has now: the library, or only that it reads it."""

    name: str
    folder_id: int
    #: It reads the library's files and writes rows beside whatever moves
    #: folders, as a refresh's last stages do: only what takes the
    #: collection alone, or must find nothing being written, waits for it.
    reading: bool
    #: Set when something waits for it.
    wanted: threading.Event = field(default_factory=threading.Event)


class LibraryLock:
    """Whether anything is currently walking or moving the library, and
    what - and, since there can be several libraries, which one.

    Not a subclass of anything in `threading`, and not holding a
    `threading.Lock` as the resource either: the lock IS the list of
    holders, and the mutex only guards reading and writing it. No
    acquisition waits for a holder - nothing in this application should
    ever wait on one, because everything that would wait is an HTTP
    request whose honest answer is "not now, this is what is happening
    instead". A look's turn alone is waited for, since it is over in a
    moment and nobody pressed for it.

    **A holder holds one library or the whole collection.** `folder_id`
    None is the whole collection, and conflicts with every other holder. A
    library's id conflicts with a whole-collection holder and with a holder
    of the same library, so two libraries can be walked or moved at once.
    The import holds its own library, and so does a folder mover whose
    packs are all in one: a rename in one library goes ahead while another
    is imported. A run, its tidy-up, and a mover across libraries hold the
    whole collection.

    **A reader holds nothing**: readers and holders do not ask about each
    other. `take_alone` is refused by either, and refuses both while it
    holds.
    """

    def __init__(self) -> None:
        self._mutex = threading.Condition()
        self._held: list[tuple[str, int | None]] = []
        #: The turns looks have now, and the libraries something waits for
        #: until a turn over them ends (None: all of them).
        self._turns: list[_Turn] = []
        self._awaited: list[int | None] = []
        #: How often each library, or the whole collection, was taken or
        #: given back by anything but a look.
        self._changes: dict[int | None, int] = {}
        #: What reads the libraries now, each as it names itself.
        self._readers: list[str] = []
        #: The holder that took the collection with `take_alone`.
        self._alone: str | None = None
        #: The packs moved to another library now: one at most.
        self._claimed: list[int] = []

    @property
    def holder(self) -> str | None:
        """What holds it, as UI text ("a run", "a pack rename", ...), or None -
        the first holder when there are several. Read without waiting, so
        it is safe to call while rendering a page. It can be stale by the
        time it is rendered - a job can finish between this read and the
        response - and a busy notice is drawn only while its slot is
        still taken: the next page load simply shows nothing.
        """
        with self._mutex:
            return self._held[0][0] if self._held else None

    def holders(self) -> list[tuple[str, int | None]]:
        """Every holder, with the library it holds (None: all of them)."""
        with self._mutex:
            return list(self._held)

    def _blocker(self, folder_id: int | None) -> str | None:
        for name, held in self._held:
            if folder_id is None or held is None or held == folder_id:
                return name
        return None

    def _had(self, folder_id: int | None) -> None:
        """Something took or gave back a library. Under the mutex."""
        self._changes[folder_id] = self._changes.get(folder_id, 0) + 1
        self._mutex.notify_all()

    def _in_the_way(self, folder_id: int | None, *, readers: bool) -> list[_Turn]:
        """The looks' turns over a library, or over any when None."""
        return [
            turn
            for turn in self._turns
            if (readers or not turn.reading) and (folder_id is None or turn.folder_id == folder_id)
        ]

    def _turns_ended(self, folder_id: int | None, blocked: Callable[[], str | None], *, readers: bool) -> str | None:
        """Have every look's turn over `folder_id` end, and wait for it:
        None, or the name of what holds the library after all. Under the
        mutex, which is let go of while it waits, so `blocked` is asked
        again each time. No look begins another turn meanwhile."""
        deadline = time.monotonic() + GIVES_WAY_WITHIN
        self._awaited.append(folder_id)
        try:
            while True:
                blocker = blocked()
                if blocker is not None:
                    return blocker
                turns = self._in_the_way(folder_id, readers=readers)
                if not turns:
                    return None
                for turn in turns:
                    turn.wanted.set()
                left = deadline - time.monotonic()
                if left <= 0:
                    logger.warning("%s did not let go of its library in %.0f seconds", turns[0].name, GIVES_WAY_WITHIN)
                    return turns[0].name
                self._mutex.wait(left)
        finally:
            self._awaited.remove(folder_id)
            self._mutex.notify_all()

    def take(self, holder: str, folder_id: int | None = None, *, packs: Collection[int] = ()) -> str | None:
        """Take the lock for `holder`, over one library or (None) the whole
        collection. Returns None when you now hold it, or the NAME OF
        WHAT ALREADY HOLDS IT when you do not. Never waits for a holder,
        and only a moment for a look's turn to end.

        `packs` are the ones whose folders `holder` is about to change: it is
        refused when one of them is being moved to another library.

        Answering with the blocker rather than a bool is what makes the
        refusal messages honest: the alternative is a caller that gets
        False and then reads `holder` a moment later, by which time the
        job it wants to name can have finished, and the message says
        "None" or has to fall back to "something else". Taking the name
        inside the same mutex means the sentence names what was actually
        in the way.

        The caller owns the release from here, including on every error
        path - see `held_by` for the request-scoped case, which is most
        of them.
        """

        def blocked() -> str | None:
            claimed = next((MOVED_PACK for pack_id in packs if pack_id in self._claimed), None)
            return claimed or self._blocker(folder_id)

        with self._mutex:
            blocker = self._turns_ended(folder_id, blocked, readers=False)
            if blocker is not None:
                return blocker
            self._held.append((holder, folder_id))
            self._had(folder_id)
            return None

    @contextmanager
    def claim(self, pack_id: int) -> Iterator[None]:
        """This pack is moved to another library until the block ends: who
        would change its folder is refused, by `packs` of `take`."""
        with self._mutex:
            self._claimed.append(pack_id)
        try:
            yield
        finally:
            with self._mutex:
                self._claimed.remove(pack_id)

    def take_when_free(
        self,
        holder: str,
        folder_ids: Collection[int],
        stop: threading.Event,
        waits_for: Callable[[str | None], None],
    ) -> bool:
        """Take each library of `folder_ids` for `holder` at one moment, once
        nothing holds any of them. `waits_for` is told what does, and None at
        the end. False when `stop` was set first."""

        def blocked() -> str | None:
            return next((blocker for blocker in map(self._blocker, folder_ids) if blocker is not None), None)

        try:
            with self._mutex:
                while not stop.is_set():
                    # Any look's turn, since the wait lets go of the mutex:
                    # one library's could begin while the other's ends.
                    blocker = self._turns_ended(None, blocked, readers=False)
                    if blocker is None:
                        for folder_id in folder_ids:
                            self._held.append((holder, folder_id))
                            self._had(folder_id)
                        return True
                    waits_for(blocker)
                    self._mutex.wait(_LOOK_SECONDS)
            return False
        finally:
            waits_for(None)

    def take_alone(self, holder: str) -> str | None:
        """Take the whole collection for `holder`, with nothing beside it:
        no other holder, and no reader. None when you now hold it, or the
        name of what is in the way, as `take`. Given back by `release`."""
        with self._mutex:
            blocker = self._turns_ended(
                None, lambda: self._blocker(None) or next(iter(self._readers), None), readers=True
            )
            if blocker is not None:
                return blocker
            self._held.append((holder, None))
            self._alone = holder
            self._had(None)
            return None

    def start_reading(self, reader: str) -> str | None:
        """Say that `reader` reads the libraries' folders from now until
        `stop_reading`. None when it may, or the name of what holds the
        collection alone."""
        with self._mutex:
            if self._alone is None:
                self._readers.append(reader)
            return self._alone

    def stop_reading(self, reader: str) -> None:
        """Idempotent, as `release` is."""
        with self._mutex:
            if reader in self._readers:
                self._readers.remove(reader)

    @property
    def alone(self) -> str | None:
        """What holds the collection alone, or None: why everything that
        reads or changes a library's folders is greyed out."""
        with self._mutex:
            return self._alone

    @property
    def in_use(self) -> str | None:
        """What holds or reads the libraries now, or None: why nothing can
        take them alone."""
        with self._mutex:
            return self._blocker(None) or next(iter(self._readers), None)

    def release(self, holder: str, folder_id: int | None = None) -> None:
        """Give back what `holder` holds over `folder_id` - the scope it
        was taken with. Callable from any thread, which is the point.

        Idempotent: releasing a lock `holder` does not hold is a no-op
        rather than an error, so a route that releases on a path where
        the worker already did cannot turn a handled refusal into a 500.
        And it releases only `holder`'s own hold: since Restart may take
        the lock over from the import (take_over), the import's worker
        finishing its last item must not hand the library back to the
        movers in the moment before the process is replaced; and two
        renames in two libraries share a name, so the scope says which.
        """
        with self._mutex:
            try:
                self._held.remove((holder, folder_id))
            except ValueError:
                return
            if holder == self._alone:
                self._alone = None
            self._had(folder_id)

    def take_over(self, holder: str, *, from_holders: Collection[str]) -> str | None:
        """Take the whole collection for `holder` when it is free OR held by
        `from_holders` alone, and by nothing else; None when you now hold it, or
        the name of what holds it. Restart's, and only for the import and a pack
        moved to another library: the two stop at the item in hand and resume
        after the restart, where another folder mover cut off mid-move would
        leave a pack half in two places."""
        with self._mutex:
            blocker = self._turns_ended(
                None, lambda: next((name for name, _ in self._held if name not in from_holders), None), readers=True
            )
            if blocker is not None:
                return blocker
            self._held = [(holder, None)]
            self._had(None)
            return None

    # --- a look's turns (GivesWay) ---

    def changes(self, folder_id: int) -> int:
        """How often anything but a look has taken or given back the
        library `folder_id`, or the whole collection: the same number
        twice means that nothing has had it in between."""
        with self._mutex:
            return self._changes.get(folder_id, 0) + self._changes.get(None, 0)

    def begin_turn(self, turn: _Turn) -> str | None:
        """Give a look its turn, or wait for a moment: None when it has it,
        or the name of what is in the way, for it to ask again."""
        with self._mutex:
            for waited in (False, True):
                blocker = self._alone if turn.reading else self._blocker(turn.folder_id)
                awaited = any(one is None or one == turn.folder_id for one in self._awaited)
                if blocker is None and not awaited:
                    self._turns.append(turn)
                    return None
                if not waited:
                    self._mutex.wait(_LOOK_SECONDS)
            return blocker or "something else"

    def end_turn(self, turn: _Turn) -> None:
        with self._mutex:
            self._turns.remove(turn)
            self._mutex.notify_all()

    def no_turns_left(self) -> None:
        """Wait until no look has a turn, of any kind: for what has seen to
        it that none begins another (the copy of the database with its
        pictures)."""
        with self._mutex:
            self._turns_ended(None, lambda: None, readers=True)

    @contextmanager
    def held_by(
        self, holder: str, folder_id: int | None = None, *, packs: Collection[int] = ()
    ) -> Iterator[str | None]:
        """The request-scoped shape: `with lock.held_by("a pack merge")
        as blocked_by:`, where `blocked_by` is None when the lock is
        yours and otherwise names what has it.

        Yields the answer rather than raising, because every caller
        already has a refusal path of its own that puts the message where
        the operator is looking - back on the merge form, back on the
        pack page - and an exception would replace those with a generic
        one. Releases on the way out only if it actually took it.
        """
        blocked_by = self.take(holder, folder_id, packs=packs)
        try:
            yield blocked_by
        finally:
            if blocked_by is None:
                self.release(holder, folder_id)


class _Either(threading.Event):
    """A look's reading step's Stop: its own, or something waiting. Read
    through is_set alone, as every cancel is (cancellation.is_cancelled)."""

    def __init__(self, *events: threading.Event, also: Callable[[], object]) -> None:
        super().__init__()
        self._events = events
        self._also = also
        self._told = False

    def is_set(self) -> bool:
        self._told = self._told or any(event.is_set() for event in self._events) or bool(self._also())
        return self._told


class GivesWay(Way):
    """A look's way through one library (execution/giving_way.py).

    `stop` ends it: a Stop pressed, or the library not its to read any
    more. `also` names what else it waits for, that holds no library, or
    answers None: a Prepare, the copy of the database with its pictures.
    `still` is asked once something else has had the library: whether the
    look is to go on with it - not once it is being refreshed, forgotten
    or taken off the list - and is answered False by setting `stop`."""

    def __init__(
        self,
        lock: LibraryLock,
        folder_id: int,
        *,
        stop: threading.Event,
        also: Callable[[], str | None] = lambda: None,
        still: Callable[[], bool] = lambda: True,
    ) -> None:
        self._lock = lock
        self._folder_id = folder_id
        self._stop = stop
        self._also = also
        self._still = still
        self._known = lock.changes(folder_id)
        self._asked_at = 0.0
        #: The reading a turn is taken in the middle of, if any.
        self._reader: _Turn | None = None
        #: Never the class's own: each turn's is put here as it begins.
        self.wanted = threading.Event()
        #: What it waits for, as the top bar says it, or None.
        self.waits_for: str | None = None

    def mark(self) -> int:
        return self._lock.changes(self._folder_id)

    def changed_since(self, mark: int) -> bool:
        return self.mark() != mark

    def _goes_on(self) -> bool:
        """Whether the library is still its to look through, asked again
        when something else has had it, and while it waits."""
        now = self.mark()
        if now != self._known or time.monotonic() - self._asked_at > 2.0:
            self._known, self._asked_at = now, time.monotonic()
            if not self._still():
                self._stop.set()
        return not self._stop.is_set()

    def _begin(self, reading: bool) -> _Turn | None:
        turn = _Turn(LOOK, self._folder_id, reading)
        while not self._stop.is_set():
            waits_for = self._also()
            if self._reader is not None and (waits_for is not None or self._reader.wanted.is_set()):
                # What waits, waits for the reading this turn would be in:
                # each would wait for the other.
                return None
            if waits_for is None:
                waits_for = self._lock.begin_turn(turn)
                if waits_for is None:
                    # Asked again with the turn in hand: what the look also
                    # waits for may have begun in between.
                    if self._also() is None and self._settled():
                        self.waits_for = None
                        self.wanted = turn.wanted
                        return turn
                    self._lock.end_turn(turn)
                    continue
            else:
                self._stop.wait(_LOOK_SECONDS)
            self.waits_for = waits_for
            self._goes_on()
        self.waits_for = None
        return None

    def _settled(self) -> bool:
        return self.mark() == self._known or self._goes_on()

    @contextmanager
    def turn(self) -> Iterator[bool]:
        turn = self._begin(reading=False)
        try:
            yield turn is not None
        finally:
            if turn is not None:
                self._lock.end_turn(turn)

    @contextmanager
    def reading(self) -> Iterator[threading.Event | None]:
        turn = self._begin(reading=True)
        self._reader = turn
        try:
            yield self._stop if turn is None else _Either(self._stop, turn.wanted, also=self._also)
        finally:
            self._reader = None
            if turn is not None:
                self._lock.end_turn(turn)


class MovesPacks(Hold):
    """What a move of packs to another library holds in the server
    (execution/move_packs.py). `also` names what it waits for besides, that
    holds no library: the copy of the database with its pictures, whose two
    files stay a pair."""

    def __init__(self, lock: LibraryLock, progress: Progress, *, also: Callable[[], str | None] = lambda: None) -> None:
        self._lock = lock
        self._progress = progress
        self._also = also

    def _waits_for(self, what: str | None) -> None:
        self._progress.waits_for = what

    @contextmanager
    def pack(self, pack_id: int) -> Iterator[None]:
        with self._lock.claim(pack_id):
            yield

    @contextmanager
    def libraries(self, folder_ids: Collection[int], stop: threading.Event) -> Iterator[bool]:
        folder_ids = tuple(dict.fromkeys(folder_ids))
        with self._taken(MOVED_PACK, folder_ids, stop) as held:
            yield held

    @contextmanager
    def reading(self, folder_id: int, stop: threading.Event) -> Iterator[bool]:
        with self._taken(MOVED_FOLDERS, (folder_id,), stop) as held:
            yield held

    @contextmanager
    def _taken(self, holder: str, folder_ids: Collection[int], stop: threading.Event) -> Iterator[bool]:
        while (waits_for := self._also()) is not None and not stop.is_set():
            self._waits_for(waits_for)
            stop.wait(_LOOK_SECONDS)
        held = self._lock.take_when_free(holder, folder_ids, stop, self._waits_for)
        try:
            yield held
        finally:
            if held:
                for folder_id in folder_ids:
                    self._lock.release(holder, folder_id)


#: What the jobs and the routes call themselves in a refusal.
#: Written as they appear mid-sentence after "the library is being walked
#: or moved by", so they are noun phrases with their article.
RUN = "a run"
TIDY = "the cut-off run being tidied up"
RENAME = "a pack rename"
MERGE = "a pack merge"
RECATEGORIZE = "a category change"
DELETE = "a pack deletion"
#: The library import holds it through discovery, the content index and
#: covers - hours at the target library - because a folder moved while
#: the index reads it would be read half in one place. It lets go as the
#: stages after Covers begin, which only read. A refresh is the same
#: import, of a library added before.
IMPORT = "a library being added or refreshed"
#: A library looked through by itself after a start of the server
#: (execution/library_look.py). In a refusal only when a turn of it does
#: not end, GIVES_WAY_WITHIN.
LOOK = "a library being looked through"
#: Delete now on the pre-check page (webui/held_deletions.py), for one
#: download at a time: its proof reads the pack, and a run must not start
#: and delete the same download under it.
DOWNLOAD_DELETION = "a download deletion"
#: Adding a library on the Libraries page's wizard, or removing or re-pointing one
#: on its tab: it changes which folders the passes walk, and re-pointing rewrites
#: every pack's path in one.
LIBRARY_CHANGE = "a change to the libraries"
#: Adding or removing a print folder on the Settings page: it takes off the
#: Prints page the prints it leaves out, which a reading meanwhile would
#: put back.
PRINT_FOLDERS = "a change to the print folders"
#: Forgetting a library holds that library while its rows go: a pass that
#: walked it meanwhile would adopt the packs it is taking out.
FORGET = "a library being forgotten"
#: Forgetting the packs gone from a library's share holds that library too: a
#: reading meanwhile would mark and unmark the packs it is taking out.
FORGET_GONE = "packs missing from the share being forgotten"
#: Renaming a library's packs by the naming rules holds that library: a
#: reading meanwhile would find folders half renamed.
RENAME_PACKS = "a library's packs being renamed"
#: Renaming the folders and files inside a library's packs that a
#: Windows computer cannot open holds that library: a reading meanwhile
#: would find a folder half renamed.
WINDOWS_NAMES = "names being made openable on Windows"
#: Removing the files a Mac left in a library holds that library: a
#: reading meanwhile would list a folder half cleaned, and could adopt a
#: pack folder about to go.
MACOS_LEFTOVERS = "Mac leftovers being removed"
#: Compacting a library's folders one level too deep holds that library:
#: a reading meanwhile would find a folder half moved up, and read its
#: files as new ones.
FOLDER_COMPACTION = "folders being compacted"
#: Adding an extension to the files in a library's packs whose name lost one,
#: and changing one that is wrong, holds that library: a reading meanwhile
#: would find a file under its new name before its row. The pass Thumbnails ->
#: Skipped ran for the second, holding a lock of its own, gave way to that
#: page.
ADDING_EXTENSIONS = "extensions and dates being corrected"
#: Removing a library's junk, and its packs holding no model when its option
#: says so, holds that library: a reading meanwhile would adopt a pack folder
#: about to go.
JUNK = "junk being removed"
#: Opening the archives inside a library's packs that hold files it lacks,
#: removing those that are copies of what it holds, and deleting a pack holding
#: only one that does not open, holds that library: a reading meanwhile would
#: find a pack's new folder under its hidden name.
ARCHIVES = "archives being processed"
#: Removing the copies inside a library's packs holds that library: a
#: reading meanwhile would read a folder half gone.
DUPLICATES = "copies being removed"
#: Reading one pack again from its page (architecture.md,
#: "Reconcile") holds that pack's
#: library: a folder moved meanwhile would be read half in one place, and
#: an import's reading would resync the same pack under it.
READ_AGAIN = "a pack being read again"
#: Folders moved out of a pack into a category, each a pack of its own,
#: hold the pack's library: a reading meanwhile would find each moved
#: folder before its row did, and adopt it as new.
FOLDER_MOVES = "folders being moved out of a pack"
#: Files or a folder deleted from a pack on its page hold the pack's
#: library: a reading meanwhile would find a file gone before its row,
#: and a mover could take the folder from under it.
FILES_DELETION = "files being deleted from a pack"
#: A category given another name on the Categories page, taken with
#: `take_alone`: the category's folder in every library, and every pack
#: in it.
CATEGORY_RENAME = "a category being renamed"
#: Several merged there, taken the same way: the packs of each, in every
#: library.
CATEGORY_MERGE = "categories being merged"
#: A pack moved to another library: for the moment in which it changes
#: places, and, of the pack alone, for as long as it is copied (`claim`).
MOVED_PACK = "a pack being moved to another library"
#: The folders of a category that moves to another library, read first where the
#: tool has not read them yet, as a refresh reads them.
MOVED_FOLDERS = "new folders being read before a move"
#: Not a folder mover: the restart takes the lock and KEEPS it, because
#: the process is about to be replaced. It is in this list so the
#: movers' refusal names it like any other holder.
RESTART = "a restart"


def busy_message(holder: str) -> str:
    """The one refusal sentence, shared by all six routes that can be
    turned away.

    One function rather than six literals for the same reason
    _busy_notice is one function: these are read by the same person on
    six different pages, and six wordings would read as six different
    problems.
    """
    return (
        f"The library is being walked or moved right now ({holder}). "
        "Nothing was changed. Try again when it finishes."
    )


def not_while(running: str) -> str:
    """What a button greyed out by `running` says under the pointer."""
    return f"Not while this runs: {running}."
