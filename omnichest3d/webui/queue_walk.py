"""Walking a selection of packs, one page at a time.

Built for the cover picker, and generalised the moment a second feature
wanted the same thing — a rename over several packs. It is a shape
rather than a feature: "show me each of these in turn, let me skip, tell
me where I am, and put me back where I started when I am done". The step
page is handed a walk; it does not contain one.

**The walk rides in the URL, not in the session.** Same choice the merge
form already made for its selection: no schema, no expiry question, and
a reload or a back button lands somewhere sensible. It has to survive
the POST as well as the GET, because the step pages act by posting, so
`fields()` exists to put it back into a form.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlencode


@dataclass(frozen=True)
class Walk:
    """Where a step page goes when it is done with this pack.

    `step` is the path segment under `/packs/{id}/` that shows one pack -
    "cover/choose", "rename". It is supplied by the route rather than
    carried in the URL: a walk that could be pointed at any page by
    editing a query string would be a redirect anyone could aim.
    """

    step: str = ""
    remaining: tuple[int, ...] = ()
    total: int = 0
    back: str = ""

    @property
    def active(self) -> bool:
        """False for a page reached from a single pack of its own, which
        must behave exactly as it did before there were walks."""
        return self.total > 0

    @property
    def position(self) -> int:
        """1-based, for "pack 3 of 12"."""
        return max(self.total - len(self.remaining), 0)

    @property
    def counted(self) -> bool:
        """A walk of one has a position, and saying "pack 1 of 1" is
        noise on a page that is plainly about one pack."""
        return self.total > 1

    def next_url(self, *, error: str = "") -> str | None:
        """The step page for the next pack, or None when this was the
        last one."""
        if not self.remaining:
            return None
        head, rest = self.remaining[0], self.remaining[1:]
        params = {"queue": ",".join(str(i) for i in rest), "qtotal": str(self.total), "back": self.back}
        if error:
            params["error"] = error
        return f"/packs/{head}/{self.step}?{urlencode(params)}"

    def fields(self) -> dict[str, str]:
        """What a step page's forms have to carry through the POST."""
        return {
            "queue": ",".join(str(i) for i in self.remaining),
            "qtotal": str(self.total),
            "back": self.back,
        }


def parse(step: str, queue: str, qtotal: int, back: str, *, safe_back) -> Walk:
    """Read a walk back off a query string or a form.

    An absent walk is the ordinary single-pack page, not a walk of length
    one - the difference decides where the reader is sent afterwards, so
    it cannot be inferred from a floor.

    `back` came in on a request, so it goes through the caller's
    `safe_back` rather than being trusted.
    """
    ids = tuple(int(part) for part in queue.split(",") if part.strip().lstrip("-").isdigit())
    if qtotal <= 0 and not ids:
        return Walk(step=step)
    # qtotal is a number off a query string; a total smaller than what is
    # still to come would print "pack -3 of 2".
    return Walk(
        step=step,
        remaining=ids,
        total=max(qtotal, len(ids) + 1),
        back=safe_back(back) if back else "",
    )
