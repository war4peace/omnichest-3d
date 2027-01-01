"""The helper relay: how a click in the browser reaches a paired
computer's helper, and how its answer comes back (architecture.md, "The
helper relay"). Step 2 of the client helper's build order.

A helper holds a long poll open (routes_helper_api's `wait`) and gets any
request queued for its computer; the browser queues one and then polls
its status. This module is the part in between, and it is deliberately
IN MEMORY:

- Everything here matters for seconds. Whether a helper is online, what
  slicers it reported, and an "open this" request that is picked up
  within a second of the click.
- A click must never wait on SQLite's write lock behind a pipeline job,
  which is exactly what a table of requests would make it do.
- A restart loses all of it, and costs one retry: a helper reconnects by
  itself, and a browser polling a request the server no longer knows is
  told to try again.

It relies on OmniChest 3D running as one process (cli.py's `serve`).
Several worker processes would need a shared queue instead.

THREADING. The wait is the only async caller; every other caller is a
sync route on anyio's thread pool. So state sits behind one
threading.Lock, and a waiter is an (event loop, asyncio.Event) pair that
anyone may wake with `call_soon_threadsafe`. Nothing is done in the
background: expiry happens lazily, at the start of each call, against an
injectable monotonic clock.

ADDRESSES ARE A ROUTING HINT, NEVER AN ACCESS CONTROL. The relay
remembers the address an online helper waits from, only while it waits,
and `resolve` uses it to guess which of the signed-in user's OWN
computers a browser is on. Nothing is counted, throttled or refused by
address (webui/auth.py's stance), and a browser can never reach another
account's computer, whatever address it appears to come from.
"""

from __future__ import annotations

import asyncio
import ipaddress
import secrets
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone

from omnichest3d.webui import helper_dist

# The longest a wait is held before it answers with nothing. Under the
# 30-60 s idle timeouts common in reverse proxies.
WAIT_SECONDS = 25.0
# How often a held wait looks at its connection and the server's state.
TICK_SECONDS = 1.0
# A helper counts as online while it waits, and for this long after a
# wait ends - the gap between one wait and the next, or a result report.
ONLINE_GRACE_SECONDS = 10.0
# A request nobody picked up by then expires, so a helper that reconnects
# minutes later never opens a slicer window nobody is waiting for.
DELIVERY_TIMEOUT_SECONDS = 15.0
# A request handed over with no result by then is "unanswered".
RESULT_TIMEOUT_SECONDS = 30.0
MAX_QUEUED_PER_COMPUTER = 5
# Waits one computer may hold at once. A connection that died without
# closing (a laptop put to sleep) is never noticed, so going over this
# ends the OLDEST wait rather than refusing the new one: a refusal would
# lock the live helper out behind its own dead connections.
MAX_WAITS_PER_COMPUTER = 2
# How long a finished request's status stays readable, and a silent
# computer's last report stays in memory.
KEEP_FINISHED_SECONDS = 300.0
# Requests held in memory at once, across the server.
MAX_REQUESTS = 1000

KIND_OPEN = "open"
KIND_IDENTIFY = "identify"
# A pack's folder in the client's file manager (architecture.md, "The
# helper relay"). What replaced the Copy local path button.
KIND_OPEN_FOLDER = "open_folder"
# The models ticked on a pack page, opened in one slicer by ONE launch
# carrying every path (architecture.md, "The helper relay"). A kind of
# its own, not a list on `open`, because the kinds a helper declares are
# what tell the server it is new enough: an older helper is never handed
# one, and the page says it needs updating.
KIND_OPEN_MODELS = "open_models"
# A model's file, selected in its folder in the client's file manager:
# the Its folder entry of a model's Open... menu. A kind of its own for
# the reason open_models is one: an older helper does not declare it, so
# it is never handed one.
KIND_SHOW_FILE = "show_file"
# The download folder in the client's file manager: the Import page's
# Open download folder. It carries no path, only the server's root for
# the folder: the helper opens the one it keeps for that root, so nothing
# inside it can be asked for.
KIND_OPEN_DOWNLOADS = "open_downloads"
# A print's file, selected in its folder: a print's Open folder. Its
# root is a library's or a print folder's, which a helper keeps apart.
KIND_SHOW_PRINT = "show_print"
# A file already sliced for a printer, opened in one program: the Open...
# menu of the Sliced files tab and of a print. Its root is a library's or a
# print folder's, as show_print's is.
KIND_OPEN_SLICED = "open_sliced"
# A document of a library, opened in the client's default program for it: Open
# on the Documents tab. It names no program, and a helper opens only the three
# endings it knows as documents.
KIND_OPEN_DOCUMENT = "open_document"
KINDS = frozenset(
    {
        KIND_OPEN,
        KIND_IDENTIFY,
        KIND_OPEN_FOLDER,
        KIND_OPEN_MODELS,
        KIND_SHOW_FILE,
        KIND_OPEN_DOWNLOADS,
        KIND_SHOW_PRINT,
        KIND_OPEN_SLICED,
        KIND_OPEN_DOCUMENT,
    }
)

# A request's life: queued -> sent -> done | failed. Or it ends as
# expired (never picked up), unanswered (picked up, no result in time),
# or withdrawn (its computer was revoked or re-keyed).
QUEUED = "queued"
SENT = "sent"
DONE = "done"
FAILED = "failed"
EXPIRED = "expired"
UNANSWERED = "unanswered"
WITHDRAWN = "withdrawn"
PENDING = frozenset({QUEUED, SENT})

# Why a wait ended without work.
ENDED_TIMEOUT = "timeout"
ENDED_REPLACED = "replaced"
ENDED_FORGOTTEN = "forgotten"
ENDED_STOPPING = "stopping"
ENDED_DISCONNECTED = "disconnected"
# What is running on the server changed: a task started, ended, paused or
# resumed. The wait answers at once so the helper's tray asks what it is.
ENDED_ACTIVITY = "activity"
HAS_WORK = "work"

# The browser's pinned computer (session_prefs.OPEN_TARGET) holds a
# computer id, or one of these.
PIN_AUTO = "auto"
PIN_NONE = "none"

# Why a browser resolved to the computer it did, or to none.
BY_PIN = "pinned"
BY_ADDRESS = "matched"
SHARED_ADDRESS = "shared"
NO_MATCH = "unmatched"
NONE_CHOSEN = "none"


class RelayRefused(Exception):
    """A request that cannot be queued. `reason` is one of the constants
    below; the route turns it into a sentence."""

    OFFLINE = "offline"
    NOT_YOURS = "not_yours"
    KIND = "kind"
    QUEUE_FULL = "queue_full"
    BUSY = "busy"

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def normalize_address(raw: str | None) -> str | None:
    """The address a client connected from, in one spelling: an
    IPv4-mapped IPv6 address becomes plain IPv4. Something that is not an
    address at all (TestClient's "testclient") is kept as it is."""
    if not raw:
        return None
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return raw
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return str(ip)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class Slicer:
    id: str
    name: str
    version: str
    technologies: tuple[str, ...]
    formats: frozenset[str]


@dataclass(frozen=True)
class HelperState:
    """What a helper reported with its latest wait. Sent every time, so a
    restarted server knows it again within one wait."""

    version: str = ""
    platform: str = ""
    #: When the helper was built (RFC 3339), empty from an old one;
    #: orders two builds of one version.
    built_at: str = ""
    kinds: frozenset[str] = frozenset()
    slicers: tuple[Slicer, ...] = ()
    #: The server library roots the helper has a folder for: each library's path
    #: as the server stores it. A helper from before then reports one.
    library_roots: tuple[str, ...] = ()
    #: The server's download folder, when the helper has a folder for
    #: it, or "".
    downloads_root: str = ""
    #: The server's print folders the helper has a folder for.
    print_roots: tuple[str, ...] = ()

    def slicer(self, slicer_id: str) -> Slicer | None:
        return next((s for s in self.slicers if s.id == slicer_id), None)

    @property
    def platform_name(self) -> str:
        """The platform as one a helper is built for: "windows" for a
        helper that names none, as every one from before Linux's does."""
        return helper_dist.platform_of(self.platform)

    def has_library(self, root: str) -> bool:
        """Whether the helper has a folder for the library at `root`."""
        return root in self.library_roots

    @property
    def opens_downloads(self) -> bool:
        """Whether the helper is new enough to know of a download folder."""
        return KIND_OPEN_DOWNLOADS in self.kinds

    def has_downloads(self, root: str) -> bool:
        """Whether the helper has a folder for the download folder at
        `root`."""
        return bool(root) and root == self.downloads_root

    @property
    def shows_prints(self) -> bool:
        """Whether the helper is new enough to show a print's file."""
        return KIND_SHOW_PRINT in self.kinds

    def has_prints(self, root: str) -> bool:
        """Whether the helper has a folder for the print folder at `root`."""
        return root in self.print_roots


@dataclass(frozen=True)
class Identity:
    """The computer a wait authenticated as: routes_helper_api builds it
    from library_db.get_client_computer_by_key_hash's row."""

    computer_id: int
    user_id: int
    name: str


@dataclass(frozen=True)
class LinkView:
    """A snapshot of one computer's connection, safe to hand to a
    template."""

    computer_id: int
    user_id: int
    name: str
    address: str | None
    state: HelperState
    connected_since: str
    online: bool


@dataclass(frozen=True)
class RequestView:
    id: str
    kind: str
    status: str
    computer_id: int
    computer_name: str
    slicer_name: str | None
    # What the request is about, for the status line: the model's file
    # name, the pack's name for an open_folder request, or "3 models" for
    # open_models (the file's own name when only one was ticked).
    model_name: str | None
    error: str | None
    detail: str | None
    #: The computer's helper's platform when the request was made
    #: ("windows", "linux"), which names what shows a folder there.
    platform: str = ""

    @property
    def pending(self) -> bool:
        return self.status in PENDING


@dataclass(frozen=True)
class Resolution:
    """Which computer a browser's clicks go to, and why.

    `computer_id` is set for a pinned or matched computer, online or not;
    `link` only when it is online. `candidates` are the user's online
    computers, for the picker."""

    computer_id: int | None
    computer_name: str | None
    reason: str
    link: LinkView | None
    candidates: tuple[LinkView, ...]


@dataclass(eq=False)
class Waiter:
    loop: asyncio.AbstractEventLoop
    event: asyncio.Event
    ended: str | None = None


@dataclass(eq=False)
class _Link:
    computer_id: int
    user_id: int
    name: str
    address: str | None
    state: HelperState
    connected_since: str
    last_contact: float
    waiters: list[Waiter] = field(default_factory=list)
    queue: deque[str] = field(default_factory=deque)


@dataclass(eq=False)
class _Request:
    id: str
    kind: str
    user_id: int
    computer_id: int
    computer_name: str
    payload: dict
    created: float
    slicer_name: str | None = None
    model_name: str | None = None
    platform: str = ""
    status: str = QUEUED
    sent_at: float | None = None
    finished_at: float | None = None
    error: str | None = None
    detail: str | None = None


def _wake(waiter: Waiter) -> None:
    try:
        waiter.loop.call_soon_threadsafe(waiter.event.set)
    except RuntimeError:
        # That loop is closed: its wait is over anyway.
        pass


class Relay:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._links: dict[int, _Link] = {}
        self._requests: dict[str, _Request] = {}

    # --- helper side ---------------------------------------------------

    @asynccontextmanager
    async def waiting(self, identity: Identity, address: str | None, state: HelperState):
        """Register a wait for `identity`'s computer for the duration of
        the block. Going over MAX_WAITS_PER_COMPUTER ends the oldest."""
        waiter = Waiter(asyncio.get_running_loop(), asyncio.Event())
        replaced = []
        with self._lock:
            now = self._clock()
            self._prune(now)
            link = self._links.get(identity.computer_id)
            if link is None:
                link = _Link(
                    computer_id=identity.computer_id,
                    user_id=identity.user_id,
                    name=identity.name,
                    address=None,
                    state=state,
                    connected_since=_now_iso(),
                    last_contact=now,
                )
                self._links[identity.computer_id] = link
            link.user_id = identity.user_id
            link.name = identity.name
            link.address = normalize_address(address)
            link.state = state
            link.last_contact = now
            link.waiters.append(waiter)
            while len(link.waiters) > MAX_WAITS_PER_COMPUTER:
                oldest = link.waiters.pop(0)
                oldest.ended = ENDED_REPLACED
                replaced.append(oldest)
        for old in replaced:
            _wake(old)
        try:
            yield waiter
        finally:
            with self._lock:
                link = self._links.get(identity.computer_id)
                if link is not None and waiter in link.waiters:
                    link.waiters.remove(waiter)
                    link.last_contact = self._clock()

    async def wait_for_work(
        self,
        computer_id: int,
        waiter: Waiter,
        should_stop: Callable[[], Awaitable[str | None]],
    ) -> str:
        """Hold until there is work for this computer (HAS_WORK) or the
        wait ends for one of the ENDED_* reasons. Takes nothing: the
        caller re-checks the key first, then calls `take`.

        `should_stop` is asked every tick, and returns ENDED_STOPPING,
        ENDED_DISCONNECTED or ENDED_ACTIVITY to end the wait early."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + WAIT_SECONDS
        while True:
            # Cleared BEFORE looking, so a wake-up that lands while we
            # look is not lost: it sets the event the wait below sees.
            waiter.event.clear()
            if waiter.ended is not None:
                return waiter.ended
            if self._has_work(computer_id):
                return HAS_WORK
            stop = await should_stop()
            if stop is not None:
                return stop
            remaining = deadline - loop.time()
            if remaining <= 0:
                return ENDED_TIMEOUT
            try:
                await asyncio.wait_for(waiter.event.wait(), timeout=min(TICK_SECONDS, remaining))
            except TimeoutError:
                pass

    def _has_work(self, computer_id: int) -> bool:
        with self._lock:
            self._prune(self._clock())
            link = self._links.get(computer_id)
            return link is not None and bool(link.queue)

    def take(self, computer_id: int) -> list[dict]:
        """Hand over everything queued for this computer, oldest first,
        and mark it sent. A second waiter gets nothing."""
        with self._lock:
            now = self._clock()
            self._prune(now)
            link = self._links.get(computer_id)
            if link is None:
                return []
            taken = []
            while link.queue:
                req = self._requests.get(link.queue.popleft())
                if req is None or req.status != QUEUED:
                    continue
                req.status = SENT
                req.sent_at = now
                taken.append(dict(req.payload))
            link.last_contact = now
            return taken

    def report_result(self, computer_id: int, request_id: str, ok: bool, error: str | None, detail: str | None) -> str:
        """Record a helper's answer. Returns "ok", "unknown" (no such
        request for this computer, or never handed over) or "already"."""
        with self._lock:
            now = self._clock()
            self._prune(now)
            req = self._requests.get(request_id)
            if req is None or req.computer_id != computer_id or req.status in (QUEUED, EXPIRED, WITHDRAWN):
                return "unknown"
            if req.status in (DONE, FAILED):
                return "already"
            # A late answer after UNANSWERED still counts: the slicer may
            # simply have been slow to start, and the status says so on
            # the next look.
            req.status = DONE if ok else FAILED
            req.error = None if ok else (error or "other")
            req.detail = detail or None
            req.finished_at = now
            link = self._links.get(computer_id)
            if link is not None:
                link.last_contact = now
            return "ok"

    def forget(self, computer_id: int) -> None:
        """The computer was revoked or re-keyed: end its waits at once and
        withdraw whatever it has not answered."""
        with self._lock:
            now = self._clock()
            link = self._links.pop(computer_id, None)
            waiters = list(link.waiters) if link is not None else []
            for waiter in waiters:
                waiter.ended = ENDED_FORGOTTEN
            for req in self._requests.values():
                if req.computer_id == computer_id and req.status in PENDING:
                    req.status = WITHDRAWN
                    req.finished_at = now
        for waiter in waiters:
            _wake(waiter)

    # --- browser side --------------------------------------------------

    def enqueue(
        self,
        *,
        kind: str,
        user_id: int,
        computer_id: int,
        payload: dict,
        requested_by: str,
        slicer_name: str | None = None,
        model_name: str | None = None,
    ) -> RequestView:
        """Queue a request for one of `user_id`'s online computers, or
        raise RelayRefused. `payload` gets the id, kind and who asked."""
        with self._lock:
            now = self._clock()
            self._prune(now)
            link = self._links.get(computer_id)
            if link is None or not self._online(link, now):
                raise RelayRefused(RelayRefused.OFFLINE)
            if link.user_id != user_id:
                raise RelayRefused(RelayRefused.NOT_YOURS)
            if kind not in link.state.kinds:
                raise RelayRefused(RelayRefused.KIND)
            if len(link.queue) >= MAX_QUEUED_PER_COMPUTER:
                raise RelayRefused(RelayRefused.QUEUE_FULL)
            if len(self._requests) >= MAX_REQUESTS:
                raise RelayRefused(RelayRefused.BUSY)
            request_id = secrets.token_urlsafe(12)
            req = _Request(
                id=request_id,
                kind=kind,
                user_id=user_id,
                computer_id=computer_id,
                computer_name=link.name,
                payload={
                    "id": request_id,
                    "kind": kind,
                    **payload,
                    "requested_by": requested_by,
                    "requested_at": _now_iso(),
                },
                created=now,
                slicer_name=slicer_name,
                model_name=model_name,
                platform=link.state.platform,
            )
            self._requests[request_id] = req
            link.queue.append(request_id)
            waiters = list(link.waiters)
            view = self._view(req)
        for waiter in waiters:
            _wake(waiter)
        return view

    def status(self, request_id: str, user_id: int) -> RequestView | None:
        """The request, if it is still known and it is this user's."""
        with self._lock:
            self._prune(self._clock())
            req = self._requests.get(request_id)
            if req is None or req.user_id != user_id:
                return None
            return self._view(req)

    def link(self, computer_id: int) -> LinkView | None:
        with self._lock:
            now = self._clock()
            self._prune(now)
            link = self._links.get(computer_id)
            return None if link is None else self._link_view(link, now)

    def resolve(self, user_id: int, address: str | None, pin: str, own: Mapping[int, str]) -> Resolution:
        """Where this browser's clicks go (module docstring, "addresses
        are a routing hint"). `own` is the user's computers, id -> name,
        from the database - the only computers ever considered."""
        with self._lock:
            now = self._clock()
            self._prune(now)
            online = [self._link_view(link, now) for link in self._links.values() if self._online(link, now)]
        candidates = tuple(
            sorted(
                (v for v in online if v.user_id == user_id and v.computer_id in own),
                key=lambda v: v.name.casefold(),
            )
        )
        by_id = {v.computer_id: v for v in candidates}
        if pin == PIN_NONE:
            return Resolution(None, None, NONE_CHOSEN, None, candidates)
        pinned = int(pin) if pin.isdigit() else None
        if pinned is not None and pinned in own:
            return Resolution(pinned, own[pinned], BY_PIN, by_id.get(pinned), candidates)
        where = normalize_address(address)
        here = [v for v in online if where is not None and v.address == where]
        if len(here) == 1 and here[0].computer_id in by_id:
            match = here[0]
            return Resolution(match.computer_id, own[match.computer_id], BY_ADDRESS, match, candidates)
        return Resolution(None, None, SHARED_ADDRESS if len(here) > 1 else NO_MATCH, None, candidates)

    # --- internals (callers hold the lock) -----------------------------

    @staticmethod
    def _online(link: _Link, now: float) -> bool:
        return bool(link.waiters) or now - link.last_contact <= ONLINE_GRACE_SECONDS

    def _link_view(self, link: _Link, now: float) -> LinkView:
        return LinkView(
            computer_id=link.computer_id,
            user_id=link.user_id,
            name=link.name,
            address=link.address,
            state=link.state,
            connected_since=link.connected_since,
            online=self._online(link, now),
        )

    @staticmethod
    def _view(req: _Request) -> RequestView:
        return RequestView(
            id=req.id,
            kind=req.kind,
            status=req.status,
            computer_id=req.computer_id,
            computer_name=req.computer_name,
            slicer_name=req.slicer_name,
            model_name=req.model_name,
            error=req.error,
            detail=req.detail,
            platform=req.platform,
        )

    def _prune(self, now: float) -> None:
        for req_id, req in list(self._requests.items()):
            if req.status == QUEUED and now - req.created > DELIVERY_TIMEOUT_SECONDS:
                req.status = EXPIRED
                req.finished_at = now
            elif req.status == SENT and req.sent_at is not None and now - req.sent_at > RESULT_TIMEOUT_SECONDS:
                req.status = UNANSWERED
                req.finished_at = now
            if req.finished_at is not None and now - req.finished_at > KEEP_FINISHED_SECONDS:
                del self._requests[req_id]
        for computer_id, link in list(self._links.items()):
            link.queue = deque(
                rid for rid in link.queue if (r := self._requests.get(rid)) is not None and r.status == QUEUED
            )
            if not link.waiters and now - link.last_contact > KEEP_FINISHED_SECONDS:
                del self._links[computer_id]
