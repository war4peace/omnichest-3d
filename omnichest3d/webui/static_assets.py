"""The scripts and the stylesheet under `webui/static`, named and served so
that a changed one reaches every browser at its next page.

Served as they were, with a `Last-Modified` and an `ETag` but no
`Cache-Control`, each browser chose for itself how long to keep a copy: a
tenth of the time since the file last changed (RFC 9111's heuristic
freshness), asking nothing until then. Measured in Chromium, that kept an
htmx unchanged since August for six days, and a hard reload did not reach
the 3D view's `viewer.js`, which the pack page imports on a click, after
the page has loaded. The templates wait for a restart while this folder is
served as it is in the checkout, so a kept copy ran beside pages newer than
itself.

Two halves:

- A page names each file it loads through `static_url`, which puts the
  file's content in its address, `?v=<12 hex digits of its SHA-256>`.
  It is worked out from the file on disk as the page is drawn, not at
  startup, so a file changed without a restart is a new address at the
  next page too.
- `StaticAssets` says how long to keep what it serves. Asked for with
  the `v` of its current content, a file is kept for a year and never
  asked for again (`immutable`): that address only ever means those
  bytes. A picture cannot have this (`http_cache.py`): its bytes can
  change behind an unchanged address. Asked for any other way, by its
  plain path as a script imports `three.core.js`, the three.js addons
  and `viewer-worker.js`, or with a `v` the file no longer has, from a
  page drawn before it changed, it is `no-cache`: the browser asks
  every time, and an unchanged file costs a 304.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from urllib.parse import parse_qs

from starlette.responses import Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

STATIC_DIR = Path(__file__).parent / "static"

KEEP = "public, max-age=31536000, immutable"
ASK_EVERY_TIME = "no-cache"

_DIGITS = 12

# One entry per file a page names: its path, the size, date and inode it
# was read at, and its version then.
_versions: dict[str, tuple[tuple[int, int, int], str]] = {}


def _identity(path: Path | str) -> tuple[int, int, int]:
    st = os.stat(path)
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def content_version(path: Path | str) -> str | None:
    """The first 12 hex digits of the file's SHA-256, or None when there is
    no such file. Read again only when its date, size or inode has
    changed, so a page costs one stat per file it names. A file that
    changed while it was read is not remembered, and is read again next
    time."""
    try:
        before = _identity(path)
        known = _versions.get(str(path))
        if known and known[0] == before:
            return known[1]
        with open(path, "rb") as handle:
            version = hashlib.file_digest(handle, "sha256").hexdigest()[:_DIGITS]
        if _identity(path) == before:
            _versions[str(path)] = (before, version)
        return version
    except OSError:
        return None


def static_url(name: str) -> str:
    """`/static/<name>?v=<its content>`: how a page names a script or the
    stylesheet. A file that is not there gets its plain address, so the
    page still draws and the browser's 404 names the file."""
    version = content_version(STATIC_DIR / name)
    return f"/static/{name}?v={version}" if version else f"/static/{name}"


def _asks_for_current(full_path: str, scope: Scope) -> bool:
    asked = parse_qs(scope.get("query_string", b"").decode("latin-1")).get("v")
    return bool(asked) and asked[-1] == content_version(full_path)


class StaticAssets(StaticFiles):
    """`StaticFiles` with a `Cache-Control` on every file it serves, on a
    304 as on a 200 (a 304 without it would renew nothing)."""

    def file_response(
        self,
        full_path: str | os.PathLike[str],
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        response.headers["Cache-Control"] = KEEP if _asks_for_current(str(full_path), scope) else ASK_EVERY_TIME
        return response
