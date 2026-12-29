"""The tool's warnings.

One list the server holds, in memory, of what is wrong with the tool as a
whole rather than with one job: Spoolman not answering is the first, and
the tool's other problems join it through items of their own. The top bar
shows an orange warning icon while the list holds anything, to every
account, and hovering it lists each warning as a link to its page.

Each warning is put under a key by what watches for it, which also takes
it away; putting one again under the same key replaces it and keeps its
place. A warning is a sentence that ends with the moment it began, when
it has one - *Spoolman has not answered since 14:02.* - so each page
writes that moment for its reader, as it writes every date.

**A notification is each warning's own choice**, apart from the icon:
`notify` says whether a computer's helper tells it once. Spoolman's sends
none.

**The helpers get the list** on the activity answer they already ask for
(`as_json`), every key, a plain user's too, and the wait a helper holds
open answers when the list changes (webui/activity.py, `running_stamp`).
The helper shows a yellow dot on its icon, the warning first in its
tooltip, and a line at the top of its menu that opens the warning's page.

**An admin can dismiss a warning**, for every account and every helper:
`listed` leaves it out until what it warns of happens again. That is

- what it warns of going away (`take`), so that its return is news;
- another `episode` of it, such as the next daily copy that fails;
- the tool needing what is missing, and not having it (`needed`;
  omnichest3d/needed.py), so that a dismissal never hides a failure.

What is dismissed is kept through `remember`'s store, so a restart does
not bring a warning back.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ToolWarning:
    #: What put it there, which alone takes it away: "spoolman".
    key: str
    #: The sentence before its moment: "Spoolman has not answered since".
    #: Without a moment the sentence is whole, its full stop added.
    words: str
    #: The page it links to, a path on this server. An admin's page
    #: (/admin/...) is a link for an admin only, and plain words for
    #: anyone else.
    page: str
    #: When it began, ISO 8601 in UTC, or None.
    since: str | None = None
    #: Whether a helper tells it in a notification, once.
    notify: bool = False
    #: Which time it is, where what puts it knows: a dismissal holds for
    #: this one alone. Empty for a fault that goes on until it is mended.
    episode: str = ""
    #: The path an admin's *Try again* posts to, or none.
    retry: str = ""
    #: That button's word.
    retry_word: str = "Try again"

    def linked_for(self, role: str) -> bool:
        """Whether an account of `role` gets the warning as a link: a
        plain user cannot open an admin's page."""
        return role == "admin" or not self.page.startswith("/admin")


def as_json(warnings: tuple[ToolWarning, ...], role: str) -> list[dict]:
    """The list for a helper (`GET /api/helper/v1/activity`). The server
    writes the line; the moment goes where it says `{since}`, which the
    helper writes in its own computer's clock, as it writes a print's
    finish. `page` is empty for an account that cannot open it, whose
    helper shows the line as words. `key` and `since` together tell one
    warning from the next, which a helper needs to tell a warning marked
    `notify` only once."""
    return [
        {
            "key": warning.key,
            "line": f"{warning.words} {{since}}." if warning.since else f"{warning.words}.",
            "since": warning.since or "",
            "page": warning.page if warning.linked_for(role) else "",
            "notify": warning.notify,
        }
        for warning in warnings
    ]


def stamp(warnings: tuple[ToolWarning, ...]) -> str:
    """The list as text that changes whenever a helper would show it
    otherwise, for the held wait's stamp."""
    return "|".join(f"{w.key}:{w.words}:{w.since}:{w.page}:{w.notify}" for w in warnings)


class Warnings:
    """The list, shared by the threads that watch and the pages that
    draw it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._listed: dict[str, ToolWarning] = {}
        #: The episode dismissed, by key.
        self._dismissed: dict[str, str] = {}
        self._save: Callable[[dict[str, str]], None] | None = None
        #: Held while saving, apart from the lock every page takes.
        self._saving = threading.Lock()

    def remember(self, dismissed: dict[str, str], save: Callable[[dict[str, str]], None]) -> None:
        """Start from what was `dismissed` before, and `save` each change."""
        with self._lock:
            self._dismissed = dict(dismissed)
            self._save = save

    def put(self, warning: ToolWarning) -> None:
        with self._lock:
            self._listed[warning.key] = warning
            again = self._dismissed.get(warning.key, warning.episode) != warning.episode
            if again:
                del self._dismissed[warning.key]
        if again:
            self._keep()

    def take(self, key: str) -> None:
        """What it warned of is over."""
        with self._lock:
            self._listed.pop(key, None)
            was = self._dismissed.pop(key, None) is not None
        if was:
            self._keep()

    def withdraw(self, key: str) -> None:
        """Leave it out for now, while it is not known to be over: a
        dismissal stays."""
        with self._lock:
            self._listed.pop(key, None)

    def dismiss(self, key: str, episode: str) -> bool:
        """Leave the warning out until it happens again. Whether it was:
        a page drawn before the next failure dismisses only the last."""
        with self._lock:
            warning = self._listed.get(key)
            if warning is None or warning.episode != episode:
                return False
            self._dismissed[key] = episode
        self._keep()
        return True

    def needed(self, key: str) -> None:
        """What it warns of was needed and missing: a dismissal ends."""
        with self._lock:
            was = self._dismissed.pop(key, None) is not None
        if was:
            self._keep()

    def listed(self) -> tuple[ToolWarning, ...]:
        """Every warning not dismissed, in the order each was first put."""
        with self._lock:
            return tuple(w for w in self._listed.values() if w.key not in self._dismissed)

    def _keep(self) -> None:
        with self._saving:
            with self._lock:
                save, dismissed = self._save, dict(self._dismissed)
            if save is None:
                return
            try:
                save(dismissed)
            except Exception:
                # It holds until the next restart.
                logger.exception("the dismissed warnings could not be saved")


_NONE = Warnings()


def of(state) -> Warnings:
    """The app's list, from its state; an empty one where the app has
    none, as a template rendered outside the app has."""
    return getattr(state, "tool_warnings", None) or _NONE
