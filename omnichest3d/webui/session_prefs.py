"""Per-session UI choices that outlive a page but not the process.

Only one lives here now: which paired computer this browser's "Open in
..." clicks go to. The pack list's sort is on the session's row, because
it lasts the whole session and a restart resets what is here.

Memory suits what is left. The Open target has a working default -
automatic matching by address - so losing it to a restart costs a click,
and it is checked against the user's own computers on every read anyway.

Keyed by the session (its token's hash, `token_hash`) rather than by
user: the same person logged in from two machines gets two, and logging
out ends one of them without touching the other.

Nothing here is authoritative. Keep it that way - the moment something
stored here has to be *true*, or has to survive a restart, it belongs in
the database.
"""

from __future__ import annotations

import threading
from collections import OrderedDict

#: Which paired computer this browser's "Open in ..." clicks go to
#: (webui/relay.py, `resolve`): "auto", "none", or a computer id - checked
#: against the user's own computers every time it is read.
OPEN_TARGET = "open_target"

#: How many sessions to remember preferences for. Nothing removes an
#: entry except a logout, and a login always makes a new token, so a
#: server left running for months would otherwise accumulate one small
#: dict per login forever. The bound is far above any real household's
#: concurrent sessions; passing it evicts whoever was least recently
#: seen, whose only cost is that their clicks go back to matching by address.
MAX_SESSIONS = 512


class SessionPreferences:
    """A bounded, in-memory map of session token -> {key: value}.

    Locked because the WebUI's route handlers are sync functions, which
    Starlette runs in a threadpool: two requests from the same household
    really can be inside `set` at the same time, and the eviction below
    is a read-modify-write over the whole mapping rather than one dict
    operation.
    """

    def __init__(self, max_sessions: int = MAX_SESSIONS) -> None:
        self._lock = threading.Lock()
        self._by_token: OrderedDict[str, dict[str, str]] = OrderedDict()
        self._max_sessions = max_sessions

    def get(self, token: str, key: str, default: str) -> str:
        with self._lock:
            prefs = self._by_token.get(token)
            if prefs is None:
                return default
            self._by_token.move_to_end(token)
            return prefs.get(key, default)

    def set(self, token: str, key: str, value: str) -> None:
        with self._lock:
            self._by_token.setdefault(token, {})[key] = value
            self._by_token.move_to_end(token)
            while len(self._by_token) > self._max_sessions:
                self._by_token.popitem(last=False)

    def forget(self, token: str) -> None:
        """Called on logout. Not on session expiry: an expired session's
        token is never presented again, so its entry is unreachable and
        the bound above is what eventually reclaims it."""
        with self._lock:
            self._by_token.pop(token, None)
