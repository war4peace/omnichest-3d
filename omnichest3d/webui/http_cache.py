"""Conditional-request handling for every image this app serves, out of
the database or off disk.

ONE definition of RFC 9110 If-None-Match, because a second one fails
invisibly: a validator comparison that quietly stops matching still
returns the right image, just never a 304, and nothing anywhere reports
a cache that has silently stopped working.

Seven days rather than a year, and deliberately NOT `immutable`. A
whole-library re-render is a real operation here - one was run - and it
replaces the bytes behind an unchanged URL. `immutable` tells the
browser not to revalidate at all, so it would pin the old image until
cache eviction. A validator plus a bounded window costs one conditional
request per week per image and keeps a re-render visible.

A window is only safe for an address whose picture does not change
within it: a browser asks again only once its copy is a week old, and a
validator alone tells it nothing sooner. The pictures do change - a
pack's cover is chosen again by an admin, by a reading, by Read again; a
model's thumbnail and preview are drawn again after an orientation is
saved or its file changes - so every page names one with the moment it
was drawn, `?v=` (versioned, below). A picture drawn again is a new
address, shown at once, and the window keeps every other load free. The
cover picker's candidate thumbnails are rendered per request and never
stored, so their validator is the source file's own mtime and size.
"""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import Response

IMAGE_MAX_AGE_SECONDS = 7 * 24 * 60 * 60
IMAGE_CACHE_CONTROL = f"private, max-age={IMAGE_MAX_AGE_SECONDS}"
#: The 3D view's mesh: kept by the browser, and asked about at every open,
#: so a file replaced, read again or converted by a newer
#: `MESH_EXPORT_VERSION` shows at once, and an unchanged one answers 304
#: with no body. Its address names no version: the pack page draws 200
#: rows a chunk with no look at the disk, and the index's time would not
#: see a file replaced by hand before the library is read again.
MESH_CACHE_CONTROL = "private, no-cache"


def versioned(url: str, drawn_at: str | None) -> str:
    """`url` with the moment its picture was drawn, `?v=<its digits>`, so a
    picture drawn again is a new address and no browser shows the old one
    from its cache. The routes ignore it: it is for the browser's cache
    alone. `drawn_at` is the row's generated_at - a pack cover's or a model
    thumbnail's - and None leaves `url` as it is."""
    if not drawn_at:
        return url
    return f"{url}?v={''.join(ch for ch in drawn_at if ch.isdigit())}"


def cache_headers(etag: str) -> dict[str, str]:
    return {"Cache-Control": IMAGE_CACHE_CONTROL, "ETag": etag}


def client_already_has(request: Request, etag: str) -> bool:
    """RFC 9110 If-None-Match: a comma-separated list, whose entries may
    be weakened with a `W/` prefix. Comparing the raw header against one
    ETag looks like it works - a browser with a single unweakened
    validator matches - and then silently stops matching the moment
    anything sends a list or weakens it, which reads as a cache that
    simply does not work."""
    header = request.headers.get("if-none-match")
    if not header:
        return False
    return any(candidate.strip().removeprefix("W/") == etag for candidate in header.split(","))


def not_modified(etag: str, cache_control: str = IMAGE_CACHE_CONTROL) -> Response:
    """304 repeats the caching headers on purpose: without them the
    client renews nothing, and its copy expires again on the original
    schedule instead of seven days from now. A mesh's says `no-cache`
    again, or the 304 would give its copy a week."""
    return Response(status_code=304, headers={"Cache-Control": cache_control, "ETag": etag})
