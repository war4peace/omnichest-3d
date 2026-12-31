"""Everything that changes the library after the fact: covers, renames,
categories, hiding, merging and deleting - plus the two thumbnail pages
that lead to a relabel.

These are the routes that take the library lock (`admin_common.
_start_holding_the_library` and the request-scoped `held_by`), because
each of them moves or removes a folder under `stl_out`.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import FileResponse, RedirectResponse, Response

from omnichest3d import access_problems, deletions, library_db, library_folders, previews_folder, settings
from omnichest3d.config import Config
from omnichest3d.constants import (
    BROWSER_PLAYABLE_VIDEO_EXTS,
    COVER_IMAGE_EXTS,
    PREVIEW_SIZE_PX,
    PREVIEW_SUFFIXES,
    THUMBNAIL_SIZE_PX,
    UNSORTED_CATEGORY_NAME,
)
from omnichest3d.execution import merge as pack_merge
from omnichest3d.execution import pack_deletion
from omnichest3d.execution import recategorize, reconcile, renaming
from omnichest3d.execution import covers, folder_moves, thumbnailing
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.paths import ensure_within, is_unsorted, pack_folder_within_library
from omnichest3d.rendering.result import SkipReason
from omnichest3d.report.render import (
    format_size,
)
from omnichest3d.webui.http_cache import IMAGE_CACHE_CONTROL, cache_headers, client_already_has, not_modified
from omnichest3d.webui.going import packs as packs_going
from omnichest3d.webui.going import picture_in, picture_of
from omnichest3d.webui import activity, cleanup, notices, queue_walk, skipped_list
from omnichest3d.webui.routes_library import selection_consumed
from omnichest3d.naming.marketing_strings import load_with_override
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.library_lock import LibraryLock
from omnichest3d.webui.deps import (
    LARGEST_OFFSET,
    get_config,
    get_db,
    get_library_lock,
    get_thumbnail_backfill_jobs,
    require_admin,
)
from omnichest3d.webui.admin_common import (
    _back_to_pack,
    _pack_or_404,
    safe_back,
)
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.pipeline_jobs import PipelineJobRunner
from omnichest3d.webui.routes_admin_jobs import hand_a_pack_to_thumbnails
from omnichest3d.webui.templating import render


logger = logging.getLogger(__name__)


# Every route below declares Depends(require_admin) itself, exactly
# as it did when they shared one module: the guard is on the route,
# so webui/route_audit.py sees it where it looks for it.
router = APIRouter(route_class=FormRoute)


def _moment(value: str, name: str) -> str | None:
    """A link's moment, in the format `thumbnail_failures.attempted_at`
    is written in (UTC, `datetime.isoformat`), so the two compare as
    text; None when the link has none. One with no zone is taken as UTC,
    which is what every stamp here is."""
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{name} is not a moment: {value!r}") from None
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc).isoformat()
    return moment.astimezone(timezone.utc).isoformat()


@router.get("/admin/thumbnails/skipped")
def thumbnails_skipped(
    request: Request,
    library: int | None = None,
    since: str = "",
    until: str = "",
    open: list[str] = Query([]),
    detailed: str = "",
    detailed_offset: int = 0,
    reason: str = "",
    detail: str = "",
    offset: int = 0,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """One library's models with no thumbnail, and what each of them
    actually is (webui/skipped_list.py).

    It says which entries are 'not a model', and why. Every answer is in
    `thumbnail_failures`: reason, detail, one row per model.

    **It is one library's**: every way in starts from a library's tab,
    so the menu marks Libraries and the title names the library. An
    address with no library, as the Import page's link was, leads to the
    Libraries page.

    **It lists what the link that opened it counted**. A library's
    Thumbnails stage counts that library's failures. An ended backfill's
    summary counts the failures it recorded in the library, and its link
    carries the backfill's start and finish (`since`, `until`): the page
    lists those, less any model tried again since - the table is
    REPLACEd on every attempt.

    Opening one list is a query for that list alone: at target scale
    the whole table is not a page, and the counts on their own answer
    most of the question.
    """
    if library is None:
        return RedirectResponse("/admin/libraries", status_code=303)
    scoped_library = library_folders.folder(conn, library)
    if scoped_library is None:
        raise HTTPException(status_code=404, detail="No such library.")
    since_at = _moment(since, "since")
    until_at = _moment(until, "until")
    given = (("library", library), ("since", since_at), ("until", until_at))
    # Past the end a list's page is empty, however far (deps.page_number).
    asked = skipped_list.Asked(
        scope={key: value for key, value in given if value is not None},
        open=frozenset(open),
        detailed=detailed,
        detailed_offset=min(max(detailed_offset, 0), LARGEST_OFFSET),
        reason=reason,
        detail=detail,
        offset=min(max(offset, 0), LARGEST_OFFSET),
    )
    sections = skipped_list.sections(conn, asked, folder_id=library, since=since_at, until=until_at)
    return render(
        request,
        "admin/thumbnails_skipped.html",
        {
            "user": session,
            "library": scoped_library,
            "sections": sections,
            "total": sum(section.count for section in sections),
            "since": since_at,
            "until": until_at,
            # Files recorded as no model are most often ones whose extension
            # is wrong - a picture named `.stl` - and the library's
            # Extensions and dates step renames them: linked, in Clean up
            # this library, while the library is not set aside.
            "not_models": any(section.reason == SkipReason.NOT_A_MODEL.value for section in sections),
            "extensions_step": (
                cleanup.wizard_url(library, "extensions") if scoped_library.set_aside_at is None else ""
            ),
        },
    )


# --- pack cover: the admin picker ---
#
# The automatic rules in execution/covers.py give every pack a cover
# where anything plausible exists - measured, 8,602 of the real 11,767 -
# and some of those picks are wrong in ways only a person can see: one
# library's Tormentors skull bust gets `Eyes_hi_poly.png`, which is a
# part render, and one pack's first image alphabetically is a scale
# diagram. Nobody is going to sit and choose 8,602 covers, but they will
# fix the one they happen to be looking at, which is what these four
# routes are for.


# Candidates arrive a chunk at a time, as the pack page's models do: one
# library's `_Warhammer` holds 18,737 images, and a tile is a picture
# the server decodes. 120 fills whole rows at every column count the
# grid takes on a desktop, 2 to 8 and 10.
_COVER_PAGE_SIZE = 120
_COVER_GROUPS = ("images", "videos", "previews")


def _cover_candidate(pack: sqlite3.Row, relative_path: str) -> Path:
    """The ONE place a caller-supplied path becomes a real file, and the
    security-relevant part of this feature.

    Whatever this returns is written into `pack_covers.relative_path`,
    and `/packs/{id}/cover/full` hands that straight to FileResponse -
    so without this, an admin-shaped request could make any file on the
    host readable through the library. `..` and an absolute path are
    both refused by ensure_within, which resolves each side so a symlink
    inside the pack cannot step out of it either.

    Extension before existence, deliberately: "that is not an image" is
    the honest message for a .stl, where "no such file" would be a
    confusing lie about a file that is plainly there.
    """
    root = Path(pack["stl_out_path"])
    resolved = ensure_within(root / relative_path, root, action="read", root_label="the pack folder")
    if resolved.suffix.lstrip(".").lower() not in COVER_IMAGE_EXTS:
        raise RuntimeError(f"{relative_path} is not an image")
    if not resolved.is_file():
        raise RuntimeError(f"{relative_path} is not a file in this pack")
    return resolved


def _video_candidate(pack: sqlite3.Row, relative_path: str) -> Path:
    """_cover_candidate for a video: the same containment, and a video's
    extension where it asks for an image's. What it returns is written
    into `pack_covers.video_path`, which `/packs/{id}/cover/video` hands
    to FileResponse."""
    root = Path(pack["stl_out_path"])
    resolved = ensure_within(root / relative_path, root, action="read", root_label="the pack folder")
    if not covers.is_video_name(resolved.name):
        raise RuntimeError(f"{relative_path} is not a video")
    if not resolved.is_file():
        raise RuntimeError(f"{relative_path} is not a file in this pack")
    return resolved


def _preview_candidate(conn: sqlite3.Connection, pack: sqlite3.Row, model_id: int) -> Path:
    """A model's full-size render, chosen by its model: the picker names a
    render that way because the database does not record which suffix the
    file has, so it is found here, newest first, the way the pack page's
    preview route finds it. Each try goes through _cover_candidate, the
    one place a path becomes a file."""
    model = library_db.get_model(conn, model_id)
    if model is None or model["pack_id"] != pack["id"]:
        raise RuntimeError("That model is not in this pack")
    for preview in previews_folder.previews_of(model["relative_path"], model["preview_by_name"]):
        try:
            return _cover_candidate(pack, preview)
        except RuntimeError:
            continue
    raise RuntimeError(f"{model['relative_path']} has no full-size picture in this pack")


COVER_STEP = "cover/choose"


def _parse_queue(queue: str, qtotal: int, back: str, step: str = COVER_STEP) -> queue_walk.Walk:
    return queue_walk.parse(step, queue, qtotal, back, safe_back=safe_back)


def _leave_cover_picker(request: Request, pack_id: int, queue: queue_walk.Walk, message: str = "") -> RedirectResponse:
    """Where to go once this pack is dealt with.

    Outside a queue this is exactly the old behaviour. Inside one, an
    ERROR keeps the reader on this pack rather than advancing - the
    chosen image could not be used, so the pack still needs one, and
    skipping it silently would be the queue quietly dropping the case
    the reader is there to fix.
    """
    if not queue.active:
        return _back_to_pack(request, pack_id, message)
    if message:
        return notices.redirect(request, f"/packs/{pack_id}/cover/choose?{urlencode(queue.fields())}", error=message)
    onward = queue.next_url()
    if onward is not None:
        return RedirectResponse(onward, status_code=303)
    return RedirectResponse(selection_consumed(queue.back or f"/packs/{pack_id}"), status_code=303)


@router.get("/packs/covers/queue")
def start_cover_queue(
    ids: list[int] = Query(default=[]),
    back: str = "/packs",
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Turn a selection into a walk through the picker, one pack at a
    time. One image cannot be the cover of several packs even in
    principle - pack_covers.relative_path is relative to the pack's own
    folder - so a selection can only ever mean "ask me about each of
    these".
    """
    live = [pack_id for pack_id in dict.fromkeys(ids) if library_db.get_pack(conn, pack_id) is not None]
    if not live:
        return RedirectResponse(safe_back(back), status_code=303)
    queue = queue_walk.Walk(step=COVER_STEP, remaining=tuple(live), total=len(live), back=safe_back(back))
    return RedirectResponse(queue.next_url(), status_code=303)


@router.get("/packs/{pack_id}/cover/choose")
def choose_pack_cover(
    pack_id: int,
    request: Request,
    queue: str = "",
    qtotal: int = 0,
    back: str = "",
    # Which group a page of candidates is of, and which page. Set by the
    # sentinel at the end of each grid, which asks for the next chunk
    # (`chunk`) - with no JS it is a plain link to a page showing it.
    group: str = "",
    page: int = 1,
    chunk: int = 0,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Its own page rather than a panel on the pack, because a pack can
    offer thousands of candidates. Both lists come from the database:
    the images from the content index, the model renders from the models
    with a thumbnail. The folder is walked only for a pack the index has
    not finished, and the page says so."""
    # What the press that brought the person here said
    # (webui/notices.py), once: no longer in the address.
    said = notices.taken(request)
    error = said.get("error", "")
    notice = said.get("notice", "")
    pack = _pack_or_404(conn, pack_id)
    walk = _parse_queue(queue, qtotal, back)
    page = max(page, 1)
    if chunk and group in _COVER_GROUPS:
        return render(
            request,
            "partials/cover_candidates.html",
            _cover_context(conn, pack, walk) | {"grid": _cover_grid(conn, pack, walk, group, page), "user": session},
        )

    return render(
        request,
        "admin/cover_picker.html",
        _cover_context(conn, pack, walk)
        | {name: _cover_grid(conn, pack, walk, name, page if group == name else 1) for name in _COVER_GROUPS}
        | {
            "walked": pack["files_indexed_at"] is None,
            # Skipping the LAST pack finishes the queue, so it spends the
            # selection exactly as choosing a cover on it would. Stopping
            # part-way does not: that is abandoning the walk, and the
            # ticks that started it are still worth something.
            "skip_url": walk.next_url() or selection_consumed(walk.back or f"/packs/{pack_id}"),
            "error": error,
            "notice": notice,
            "user": session,
        },
    )


def _cover_page(conn: sqlite3.Connection, pack: sqlite3.Row, group: str, page: int) -> tuple[list, bool]:
    """One page of one group of candidates, and whether another follows.
    The whole list is read for each - from the database, a third of a
    second for the pack with the most files in one library - and nothing
    is held between chunks, so a pack that changes between two can
    repeat or skip a tile, as the pack page's model rows can."""
    if group == "previews":
        # Offered as a second group rather than mixed in: a pack with no
        # photograph of its own still has to be choosable, and for 102 of
        # one library's 246 packs its model renders are the only
        # pictures.
        candidates: list = covers.model_previews(conn, pack["id"])
    elif group == "videos":
        # A group of their own, as the model renders are: a frame is not
        # a picture the pack holds, and the tile says it is a video.
        candidates = (
            covers.indexed_pack_videos(conn, pack["id"])
            if pack["files_indexed_at"] is not None
            else covers.list_pack_videos(Path(pack["stl_out_path"]))
        )
    elif pack["files_indexed_at"] is not None:
        candidates = covers.indexed_pack_images(conn, pack["id"])
    else:
        candidates = covers.list_pack_images(
            Path(pack["stl_out_path"]), library_db.pack_original_images(conn, pack["id"])
        )
    start = (page - 1) * _COVER_PAGE_SIZE
    return candidates[start : start + _COVER_PAGE_SIZE], len(candidates) > start + _COVER_PAGE_SIZE


def _cover_context(conn: sqlite3.Connection, pack: sqlite3.Row, walk: queue_walk.Walk) -> dict:
    """What every tile needs, on the page and in a chunk alike: the pack,
    the walk its forms carry, and which candidate is the cover now."""
    current = library_db.get_pack_cover(conn, pack["id"])
    current_path = current["relative_path"] if current is not None else None
    stem, dot, suffix = (current_path or "").rpartition(".")
    return {
        "pack": pack,
        "queue": walk,
        "current_path": current_path,
        # A video cover's picture is its poster in `_img_`, so the page
        # names it, and marks its tile, by the video.
        "current_video": current["video_path"] if current is not None else None,
        # Which videos the hover can play rather than show a frame of.
        "playable_videos": BROWSER_PLAYABLE_VIDEO_EXTS,
        "current_source": current["source"] if current is not None else None,
        # A model render is named by its model, so the cover it would be
        # is matched by the file's path without the suffix.
        "current_preview": stem if dot and f".{suffix}".lower() in PREVIEW_SUFFIXES else None,
    }


def _cover_grid(conn: sqlite3.Connection, pack: sqlite3.Row, walk: queue_walk.Walk, group: str, page: int) -> dict:
    """One grid's page of candidates and its sentinel's two links: the
    next chunk for htmx, and for a reader without JavaScript the page
    showing it."""
    listed, more = _cover_page(conn, pack, group, page)
    fields = {**(walk.fields() if walk.active else {}), "group": group, "page": page + 1}
    url = f"/packs/{pack['id']}/cover/choose"
    return {
        "group": group,
        "candidates": listed,
        "next_url": f"{url}?{urlencode({**fields, 'chunk': 1})}" if more else None,
        "next_page_url": f"{url}?{urlencode(fields)}" if more else None,
    }


@router.post("/packs/{pack_id}/cover")
def set_pack_cover(
    pack_id: int,
    request: Request,
    relative_path: str = Form(""),
    # A model's render rather than an image: the picker names one by its
    # model (_preview_candidate). One of the three is always sent.
    model_id: int = Form(0),
    # A video: its frame becomes the picture, and the card plays it on a
    # hover, as an automatic video cover's does.
    video_path: str = Form(""),
    queue: str = Form(""),
    qtotal: int = Form(0),
    back: str = Form(""),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """RENDER FIRST, record second, and the order is the point.

    set_pack_cover nulls the stored thumbnail whenever the path changes,
    and both the card and the detail page treat "has a cover" as
    "generated_at is not null" - so recording a choice that then fails
    to render would leave the pack showing a borrowed model thumbnail
    while holding an 'admin' row that no automatic rule is allowed to
    replace. Silently, and permanently. Rendering first means a cover
    that will not decode is refused with a message and changes nothing.
    """
    pack = _pack_or_404(conn, pack_id)
    walk = _parse_queue(queue, qtotal, back)
    if video_path:
        return _choose_video(request, conn, pack, walk, video_path)
    try:
        if model_id:
            chosen = _preview_candidate(conn, pack, model_id)
        elif relative_path:
            chosen = _cover_candidate(pack, relative_path)
        else:
            raise RuntimeError("No picture was chosen")
    except RuntimeError as exc:
        return _leave_cover_picker(request, pack_id, walk, str(exc))

    # The resolved path, not the submitted string: `./a.jpg` and
    # `Renders/../Renders/a.jpg` are the same file, and the database
    # should hold the one form reconcile will compare against.
    stored = chosen.relative_to(Path(pack["stl_out_path"]).resolve()).as_posix()
    drawn = covers.render_cover_thumbnail(chosen)
    if drawn.image is None:
        return _leave_cover_picker(request, pack_id, walk, f"{stored} could not be used as a cover: {drawn.describe()}")

    library_db.set_pack_cover(conn, pack_id, stored, covers.COVER_SOURCE_ADMIN, covers.sha1_of(chosen))
    library_db.record_pack_cover_thumbnail(conn, pack_id, drawn.image)
    return _leave_cover_picker(request, pack_id, walk)


def _choose_video(
    request: Request, conn: sqlite3.Connection, pack: sqlite3.Row, walk: queue_walk.Walk, video_path: str
) -> RedirectResponse:
    """A video chosen as the cover: drawn first and recorded second, as a
    picture is (set_pack_cover). The row is the shape an automatic video
    cover has - the poster as its picture, the video beside it, the hash
    the video's - with the admin's source, so no rule replaces it."""
    pack_dir = Path(pack["stl_out_path"])
    try:
        chosen = _video_candidate(pack, video_path)
        digest = covers.sha1_of(chosen)
    except (RuntimeError, OSError) as exc:
        return _leave_cover_picker(request, pack["id"], walk, str(exc))
    video = chosen.relative_to(pack_dir.resolve()).as_posix()
    poster, drawn = covers.draw_video_cover(pack_dir.resolve(), video)
    if drawn.image is None:
        return _leave_cover_picker(
            request, pack["id"], walk, f"{video} could not be used as a cover: {drawn.describe()}"
        )
    library_db.set_pack_cover(conn, pack["id"], poster, covers.COVER_SOURCE_ADMIN, digest, video_path=video)
    library_db.record_pack_cover_thumbnail(conn, pack["id"], drawn.image)
    return _leave_cover_picker(request, pack["id"], walk)


@router.post("/packs/{pack_id}/cover/clear")
def clear_pack_cover(
    pack_id: int,
    request: Request,
    queue: str = Form(""),
    qtotal: int = Form(0),
    back: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Undoing a choice re-runs the rules HERE, in this request.

    Clearing the row alone would leave the pack with no cover at all
    until somebody ran a reconcile pass over the whole library - which
    reads as the button having broken the pack rather than restored it.
    The sweep runs too, for the same reason the accept path runs it: an
    automatic pick that turns out to be a shared vendor logo must be
    dropped by the same rule here as everywhere else.
    """
    pack = _pack_or_404(conn, pack_id)
    pack_dir = Path(pack["stl_out_path"])
    library_db.clear_pack_cover(conn, pack_id)
    scan = scan_pack(pack_dir)
    detected = covers.detect_cover(
        conn, pack_id, pack_dir, pack_dir.name, scan.manifest_entries, load_with_override(config.config_path)
    )
    if detected is not None:
        covers.render_and_record(conn, pack_id, pack_dir)
    library_db.delete_duplicate_automatic_covers(conn, covers.SWEEP_EXEMPT_SOURCES)
    return _leave_cover_picker(request, pack_id, _parse_queue(queue, qtotal, back))


@router.get("/packs/{pack_id}/cover/candidate")
def pack_cover_candidate(
    pack_id: int,
    path: str,
    request: Request,
    # "full" is the hover preview's size, asked for only once a pointer
    # has rested on a candidate for a second. Anything else is the grid's
    # size, so a hand-typed value degrades to the cheap render.
    size: str = "thumb",
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """One candidate, downsampled on the fly and never stored.

    Serving the originals instead would be simpler and wrong: the
    largest pack-root image measured in the real library is 42 MB, and a
    74-image pack would put a few hundred megabytes on one page. The
    validator is the file's own mtime and size, so a browser revisiting
    the picker re-fetches nothing.

    Two sizes, because this is also the only place a person can look at
    an image they are choosing between: the grid asks for
    THUMBNAIL_SIZE_PX and the hover panel for PREVIEW_SIZE_PX. **The
    size is part of the validator**, or the browser answers the hover's
    request out of cache with the 256 px copy it already has for the
    grid - same URL path, same file, same mtime, and a preview that is
    not a preview.
    """
    pack = _pack_or_404(conn, pack_id)
    # A video's tile is a frame of it, drawn the same way and as rarely:
    # the validator is the video's own.
    is_video = covers.is_video_name(path)
    try:
        chosen = _video_candidate(pack, path) if is_video else _cover_candidate(pack, path)
        stat_result = chosen.stat()
    except (RuntimeError, OSError):
        raise HTTPException(status_code=404, detail="No such image in this pack") from None

    size_px = PREVIEW_SIZE_PX if size == "full" else THUMBNAIL_SIZE_PX
    etag = f'"{stat_result.st_mtime_ns}-{stat_result.st_size}-{size_px}"'
    if client_already_has(request, etag):
        return not_modified(etag)
    if is_video:
        drawn = covers.video_frame_thumbnail(chosen, size_px)
    else:
        drawn = covers.render_cover_thumbnail(chosen, size_px)
    if drawn.image is None:
        raise HTTPException(status_code=404, detail=f"Cannot render this image: {drawn.describe()}")
    return Response(content=drawn.image, media_type="image/jpeg", headers=cache_headers(etag))


@router.get("/packs/{pack_id}/cover/candidate/video")
def pack_cover_candidate_video(
    pack_id: int,
    path: str,
    request: Request,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """A video the picker offers, played in the hover panel as a video
    cover is on its card (`/packs/{id}/cover/video`), and served the same
    way: straight off disk, answering Range requests. Only a format a
    browser plays; the tile of any other shows its frame at the hover's
    size instead."""
    pack = _pack_or_404(conn, pack_id)
    try:
        chosen = _video_candidate(pack, path)
        if chosen.suffix.lstrip(".").lower() not in BROWSER_PLAYABLE_VIDEO_EXTS:
            raise RuntimeError(f"{path} is not a video a browser plays")
        stat_result = chosen.stat()
    except (RuntimeError, OSError):
        raise HTTPException(status_code=404, detail="No such video in this pack") from None
    response = FileResponse(chosen, stat_result=stat_result)
    etag = response.headers["etag"]
    if client_already_has(request, etag):
        return not_modified(etag)
    response.headers["Cache-Control"] = IMAGE_CACHE_CONTROL
    return response


# --- one pack read again ---


@router.post("/packs/{pack_id}/read-again")
def read_pack_again(
    pack_id: int,
    request: Request,
    # "cover" when pressed in Choose cover, which it goes back to with
    # the walk it was in; otherwise the pack's page.
    to: str = Form(""),
    queue: str = Form(""),
    qtotal: int = Form(0),
    back: str = Form(""),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    config: Config = Depends(get_config),
    lock: LibraryLock = Depends(get_library_lock),
    thumbnail_jobs: PipelineJobRunner = Depends(get_thumbnail_backfill_jobs),
):
    """Read again: one pack's models, content index and cover brought in
    line with its folder, as a reading does for each pack (architecture.md,
    "Reconcile", *One pack is
    read again on its own*). Over the pack's library under the lock, in
    this request: one pack is one walk. The page it goes back to says
    what was found.

    Then its models to draw - added, changed, or never drawn - go to the
    thumbnail backfill, as a run's new models do, and the page says so:
    once the lock is let go, which a reading of the library would want."""
    pack = _pack_or_404(conn, pack_id)
    walk = _parse_queue(queue, qtotal, back)

    def leave(*, error: str = "", notice: str = "") -> RedirectResponse:
        said = {"error": error} if error else {"notice": notice}
        if to == "cover":
            fields = walk.fields() if walk.active else {}
            where = f"/packs/{pack_id}/cover/choose" + (f"?{urlencode(fields)}" if fields else "")
            return notices.redirect(request, where, **said)
        return notices.redirect(request, f"/packs/{pack_id}", **said)

    with lock.held_by(lib_lock.READ_AGAIN, pack["folder_id"]) as blocked_by:
        if blocked_by is not None:
            return leave(error=lib_lock.busy_message(blocked_by))
        try:
            library = library_folders.library_of(conn, pack)
            refusal = library_folders.read_refusal(conn, library)
            if refusal is not None:
                return leave(error=refusal)
            pack_folder_within_library(pack["stl_out_path"], library.path, action="read again")
            reading = reconcile.read_pack_again(
                conn,
                pack_id,
                load_with_override(config.config_path),
                prefer_video=settings.saved_or_default(conn, settings.PREFER_VIDEO_COVER),
            )
        except RuntimeError as exc:
            # ReadAgainRefused, and the containment guards'.
            return leave(error=str(exc))
    summary = reading.summary()
    logger.info("%s read %s again: %s", session["display_name"], pack["stl_out_path"], summary)
    to_draw = len(
        library_db.pack_models_to_draw(
            conn, pack_id, tuple(sorted(thumbnailing.RENDERABLE_EXTS)), drawing=thumbnailing.DRAWING_VERSION
        )
    )
    drawing = hand_a_pack_to_thumbnails(config, thumbnail_jobs, pack["folder_id"], to_draw)
    if drawing:
        activity.changed(request)
    return leave(notice=f"{summary} {drawing}".strip())


# --- pack delete ---


RENAME_STEP = "rename"


def _leave_rename(request: Request, pack_id: int, walk: queue_walk.Walk, message: str = "") -> RedirectResponse:
    """Where to go once this pack is dealt with. Outside a walk this is
    the pack's own page, exactly as a rename reached from there should
    behave; inside one, an error keeps the reader on this pack, because
    the name they asked for is not the name it now has."""
    if not walk.active:
        return _back_to_pack(request, pack_id, message)
    if message:
        return notices.redirect(request, f"/packs/{pack_id}/rename?{urlencode(walk.fields())}", error=message)
    onward = walk.next_url()
    if onward is not None:
        return RedirectResponse(onward, status_code=303)
    return RedirectResponse(selection_consumed(walk.back or f"/packs/{pack_id}"), status_code=303)


@router.get("/packs/rename/queue")
def start_rename_queue(
    ids: list[int] = Query(default=[]),
    back: str = "/packs",
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Turn a selection into a walk through the rename form, one pack at
    a time. A rename needs a name typed for each pack, so a selection
    cannot mean one edit applied to all of them - the same reason the
    cover picker walks rather than writes in bulk. (A find-and-replace
    across many names is a different and much riskier feature, and
    nobody has asked for it.)"""
    live = [pack_id for pack_id in dict.fromkeys(ids) if library_db.get_pack(conn, pack_id) is not None]
    if not live:
        return RedirectResponse(safe_back(back), status_code=303)
    walk = queue_walk.Walk(step=RENAME_STEP, remaining=tuple(live), total=len(live), back=safe_back(back))
    return RedirectResponse(walk.next_url(), status_code=303)


@router.get("/packs/{pack_id}/rename")
def rename_pack_form(
    pack_id: int,
    request: Request,
    queue: str = "",
    qtotal: int = 0,
    back: str = "",
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    # What the press that brought the person here said
    # (webui/notices.py), once: no longer in the address.
    said = notices.taken(request)
    error = said.get("error", "")
    pack = _pack_or_404(conn, pack_id)
    walk = _parse_queue(queue, qtotal, back, RENAME_STEP)
    return render(
        request,
        "admin/rename.html",
        {
            "pack": pack,
            "category": pack["category"] or Path(pack["stl_out_path"]).parent.name,
            # Said before a name is typed, not after: the form is the
            # rename's confirmation.
            "refusal": _write_refusal(conn, pack, "renamed"),
            "walk": walk,
            "skip_url": walk.next_url() or selection_consumed(walk.back or f"/packs/{pack_id}"),
            "error": error,
            "user": session,
        },
    )


@router.post("/packs/{pack_id}/rename")
def rename_pack(
    pack_id: int,
    request: Request,
    new_name: str = Form(""),
    queue: str = Form(""),
    qtotal: int = Form(0),
    back: str = Form(""),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    config: Config = Depends(get_config),
    lock: LibraryLock = Depends(get_library_lock),
):
    walk = _parse_queue(queue, qtotal, back, RENAME_STEP)
    # Held across the plan as well as the apply: plan_rename checks that
    # the destination name is free, and a lock taken after that check is a
    # lock taken after the thing it was meant to make true stopped being
    # decidable. Over the pack's own library, so a rename in one goes ahead
    # while another is imported.
    scope = library_db.library_folder_of_pack(conn, pack_id)
    with lock.held_by(lib_lock.RENAME, scope, packs=(pack_id,)) as blocked_by:
        if blocked_by is not None:
            return _leave_rename(request, pack_id, walk, lib_lock.busy_message(blocked_by))
        try:
            plan = renaming.plan_rename(conn, config, pack_id=pack_id, new_name=new_name)
            # A rename by hand is the name chosen for the pack: the naming
            # rules leave it alone from now on.
            renaming.apply_rename(conn, config, plan, chosen=True)
        except renaming.RenameRefused as e:
            return _leave_rename(request, pack_id, walk, str(e))
        except RuntimeError as e:
            # pack_folder_within_library's containment and depth guards.
            return _leave_rename(request, pack_id, walk, str(e))
    return _leave_rename(request, pack_id, walk)


@router.post("/packs/{pack_id}/revert-name")
def revert_pack_name(
    pack_id: int,
    request: Request,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    config: Config = Depends(get_config),
    lock: LibraryLock = Depends(get_library_lock),
):
    """Revert: the name the pack's folder had before the import's renaming
    put back. Through the rename's own checks, under its lock: a name another
    pack has taken since is refused in the rename's sentence, and the
    original is kept. Once back, there is nothing left to revert, so the
    original goes, and the name is the one chosen for the pack: a later
    renaming leaves it alone. No pop-up: it is a rename, and the old name is
    on the page beside it."""
    row = library_db.get_pack(conn, pack_id)
    if row is None:
        raise HTTPException(status_code=404, detail="No such pack")
    if row["original_name"] is None:
        return _back_to_pack(request, pack_id)
    scope = library_db.library_folder_of_pack(conn, pack_id)
    with lock.held_by(lib_lock.RENAME, scope, packs=(pack_id,)) as blocked_by:
        if blocked_by is not None:
            return _back_to_pack(request, pack_id, lib_lock.busy_message(blocked_by))
        try:
            plan = renaming.plan_rename(conn, config, pack_id=pack_id, new_name=row["original_name"])
            renaming.apply_rename(conn, config, plan, original=library_db.ORIGINAL_CLEARED, chosen=True)
        except renaming.RenameRefused as e:
            return _back_to_pack(request, pack_id, str(e))
        except RuntimeError as e:
            # pack_folder_within_library's containment and depth guards.
            return _back_to_pack(request, pack_id, str(e))
    return _back_to_pack(request, pack_id)


@router.post("/packs/bulk/hidden")
def bulk_hide(
    ids: list[int] = Form(default=[]),
    hidden: str = Form("on"),
    back: str = Form("/packs"),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Hide or show a selection. No confirmation page, by the rule the
    dock already follows: a confirmation is for damage that is expensive
    to undo, and this is one click to reverse with the button that does
    it sitting beside the one that did it. Nothing is moved or deleted -
    hiding changes who is shown a pack, not the pack."""
    library_db.set_pack_hidden(conn, ids, hidden=(hidden == "on"))
    return RedirectResponse(selection_consumed(safe_back(back)), status_code=303)


@router.get("/packs/{pack_id}/delete/confirm")
def confirm_delete_pack(
    pack_id: int,
    request: Request,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    config: Config = Depends(get_config),
):
    """What deleting this pack takes with it, before anything goes: its
    picture, its folder, its models and their size, its tags, who marked
    it, what is set on its models, and the print jobs that lose their link
    - the pack as every list of packs going reads it (webui/going.py).

    The pack page opens this in a pop-up - its Delete pack link is marked
    data-fetch-modal, so base.html fetches it with HX-Request and the
    answer is the fragment alone. Without JavaScript the same link is this
    page, whole."""
    pack = library_db.get_pack(conn, pack_id)
    going = packs_going(conn, [pack_id]).get(pack_id)
    if pack is None or going is None:
        raise HTTPException(status_code=404, detail="No such pack")
    template = (
        "partials/pack_delete_confirm.html" if request.headers.get("hx-request") else "admin/pack_delete_confirm.html"
    )
    return render(
        request,
        template,
        {
            "pack": pack,
            "refusal": _write_refusal(conn, pack, "deleted"),
            "folder": library_folders.shown_path(conn, pack),
            "folder_gone": _folder_gone(pack["stl_out_path"]),
            "going": going,
            "model_size": format_size(going.model_bytes),
            "user": session,
        },
    )


def _write_refusal(conn: sqlite3.Connection, pack: sqlite3.Row, doing: str) -> str | None:
    """Why `pack` cannot be `doing` ("renamed", "deleted") now, in the
    sentence its library gives (library_folders.refusal), or None. For
    the page that confirms a writer, so the refusal is said before
    anything is pressed."""
    try:
        library = library_folders.library_of(conn, pack)
    except RuntimeError as exc:
        return str(exc)
    return library_folders.refusal(conn, library, doing).sentence


def _folder_gone(stl_out_path: str) -> bool:
    """One lstat, and only absence counts: a folder the server may not
    look at is not said to be gone (access_problems)."""
    try:
        os.lstat(stl_out_path)
        return False
    except OSError as exc:
        return access_problems.is_absent(exc)


@router.get("/admin/packs/delete")
def confirm_delete_packs(
    request: Request,
    ids: list[int] = Query(default=[]),
    back: str = Query("/packs"),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    config: Config = Depends(get_config),
):
    """The dock's Delete...: what deleting the ticked packs takes with
    them, before anything goes - the totals, then one line per pack.
    Opened in the same pop-up as a pack page's Delete pack (base.html,
    data-fetch-modal on the dock's button), so an HX-Request is answered
    with the fragment alone; without JavaScript the button is a GET to
    this page, whole."""
    selected = library_db.selected_pack_rows(conn, ids)
    # A pack whose library cannot be written is kept, and said so here, before
    # anything is pressed. Asked once per library: the answer is the
    # filesystem's.
    by_library: dict[int | None, str | None] = {}
    rows, kept = [], {}
    for row in selected:
        if row["folder_id"] not in by_library:
            by_library[row["folder_id"]] = _write_refusal(conn, library_db.get_pack(conn, row["id"]), "deleted")
        refusal = by_library[row["folder_id"]]
        if refusal is None:
            rows.append(row)
        else:
            kept.setdefault(refusal, []).append(row)
    packs = [(row, _folder_gone(row["stl_out_path"])) for row in rows]
    going_ids = [row["id"] for row in rows]
    # Every tag on any of them, once each, as Delete pack names one
    # pack's: the delete takes every one.
    tags = library_db.tags_for_packs(conn, going_ids, user_id=None)
    libraries = library_folders.folders(conn)  # once, not twice per pack
    template = (
        "partials/packs_delete_confirm.html" if request.headers.get("hx-request") else "admin/packs_delete_confirm.html"
    )
    return render(
        request,
        template,
        {
            "packs": [
                {"row": row, "folder": library_folders.shown_path(conn, row, libraries), "gone": gone,
                 "size": format_size(row["model_bytes"])}
                for row, gone in packs
            ],
            "kept": list(kept.items()),
            "gone_count": sum(gone for _, gone in packs),
            "summary": library_db.pack_deletion_summary(conn, going_ids),
            "tags": sorted({name for names in tags.values() for name in names}, key=str.casefold),
            "model_size": format_size(sum(row["model_bytes"] for row in rows)),
            # See _merge_form: the selection can name a pack that has gone.
            "vanished": len(set(ids)) - len(selected),
            "back": safe_back(back),
            "user": session,
        },
    )


@router.post("/admin/packs/delete")
def delete_packs(
    request: Request,
    ids: list[int] = Form(default=[]),
    back: str = Form("/packs"),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    lock: LibraryLock = Depends(get_library_lock),
):
    """Deletes each ticked pack exactly as Delete pack deletes one, and
    carries on past one that will not go: that pack stays, brought in line
    with what is left, and the rest are no reason to stop. The library
    lock is taken once, for the whole selection.

    All gone: back to the list, with the selection spent. Otherwise a page
    names each pack that stayed and why, and leaves only those in the
    selection, so Delete... again is a retry of exactly them."""
    back = safe_back(back)
    packs = library_db.selected_pack_rows(conn, ids)
    if not packs:
        return RedirectResponse(selection_consumed(back), status_code=303)

    who = session["display_name"]
    chosen = [row["id"] for row in packs]
    scope = library_folders.one_library_of(conn, chosen)
    blocked_by = lock.take(lib_lock.DELETE, scope, packs=chosen)
    if blocked_by is not None:
        deletions.log.warning(
            "%s could not delete %s: the library was busy (%s)", who, _packs(len(packs)), blocked_by
        )
        return render(
            request,
            "admin/packs_delete_result.html",
            {"deleted": [], "failed": [], "busy": lib_lock.busy_message(blocked_by), "back": back, "user": session},
        )
    deleted: list[int] = []
    failed: list[tuple[sqlite3.Row, str]] = []
    try:
        for row in packs:
            # The whole row, which is what pack_deletion.delete_pack works from - the
            # list above holds only what the confirmation shows.
            pack = library_db.get_pack(conn, row["id"])
            if pack is None:
                continue
            problem = pack_deletion.delete_pack(conn, config, pack, who)
            if problem is None:
                deleted.append(pack["id"])
            else:
                failed.append((pack, problem))
    finally:
        lock.release(lib_lock.DELETE, scope)

    if not failed:
        return RedirectResponse(selection_consumed(back), status_code=303)
    return render(
        request,
        "admin/packs_delete_result.html",
        {"deleted": deleted, "failed": failed, "busy": "", "back": back, "user": session},
    )


def _packs(count: int) -> str:
    return "1 pack" if count == 1 else f"{count} packs"


# --- merging several packs into one ---
#
# architecture.md, "Merging several packs into one". Three routes rather
# than one, because this is a one-way operation on the permanent library:
# a GET that shows what was selected, a POST that computes the real plan
# and shows it, and a POST that does it. The middle step is not
# ceremony - plan_merge is where every refusal lives, so it is also the
# only place that can tell the admin what the subfolders will actually be
# called and which category the pack is about to land in.


def _commonest_category(names: list[str]) -> str:
    """The category most of the selected packs already live in. The common
    case is a merge inside one category, and the admin should not have to
    re-pick what the selection already says."""
    return max(set(names), key=names.count) if names else UNSORTED_CATEGORY_NAME


def _categories_to_choose(conn: sqlite3.Connection) -> list[str]:
    """What a pack can be moved to: every category but `_UNSORTED`, which
    grows only by importing (library_moves.refuse_unsorted)."""
    return [name for name in library_db.list_categories(conn) if not is_unsorted(name)]


def _merge_form(
    request: Request,
    session,
    conn: sqlite3.Connection,
    config: Config,
    *,
    pack_ids: list[int],
    folder_name: str = "",
    category: str = "",
    error: str = "",
):
    rows = [row for row in (library_db.get_pack(conn, pack_id) for pack_id in pack_ids) if row is not None]
    stats = library_db.pack_merge_stats(conn, [row["id"] for row in rows])
    # A selection is held in the browser and outlives the packs in it -
    # a merge consumes several ids and makes one. Saying so beats a page
    # that just says zero and leaves the reader to work out why.
    vanished = len(set(pack_ids)) - len(rows)
    source_categories = [Path(row["stl_out_path"]).parent.name for row in rows]
    # `_UNSORTED` is offered only to packs that are all in it.
    sorted_ones = [name for name in source_categories if not is_unsorted(name)]
    offered = _categories_to_choose(conn) if sorted_ones else library_db.list_categories(conn)
    # Refused on the form itself, before a name is typed: packs from two
    # libraries, or one that cannot be written now.
    refusal = None
    if len(rows) >= pack_merge.MIN_PACKS_TO_MERGE:
        try:
            pack_merge.library_of_merge(conn, rows)
        except pack_merge.MergeRefused as e:
            refusal = str(e)
    return render(
        request,
        "admin/merge.html",
        {
            "refusal": refusal,
            "packs": [(row, stats[row["id"]]) for row in rows],
            "pack_ids": [row["id"] for row in rows],
            "folder_name": folder_name or pack_merge.suggest_folder_name([row["display_name"] for row in rows]),
            "category": category or _commonest_category(sorted_ones or source_categories),
            "categories": offered,
            "min_packs": pack_merge.MIN_PACKS_TO_MERGE,
            "vanished": vanished,
            "error": error,
            "user": session,
        },
    )


@router.get("/admin/packs/merge")
def merge_packs_form(
    request: Request,
    ids: list[int] = Query(default=[]),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    config: Config = Depends(get_config),
):
    return _merge_form(request, session, conn, config, pack_ids=ids)


def _resolve_category(category: str, new_category: str) -> str:
    """A typed name wins over the dropdown, so an admin who fills in the
    new-category box does not also have to remember to reset the select
    beside it."""
    return new_category.strip() or category


@router.post("/admin/packs/merge/preview")
def merge_packs_preview(
    request: Request,
    ids: list[int] = Form(default=[]),
    folder_name: str = Form(""),
    category: str = Form(""),
    new_category: str = Form(""),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    config: Config = Depends(get_config),
):
    resolved = _resolve_category(category, new_category)
    try:
        plan = pack_merge.plan_hand_merge(conn, config, pack_ids=ids, category=resolved, folder_name=folder_name)
    except pack_merge.MergeRefused as e:
        return _merge_form(
            request, session, conn, config,
            pack_ids=ids, folder_name=folder_name, category=resolved, error=str(e),
        )
    return render(
        request,
        "admin/merge_confirm.html",
        {
            "plan": plan,
            "pack_ids": [source.pack_id for source in plan.sources],
            "user": session,
        },
    )


@router.post("/admin/packs/merge")
def merge_packs_apply(
    request: Request,
    ids: list[int] = Form(default=[]),
    folder_name: str = Form(""),
    category: str = Form(""),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    config: Config = Depends(get_config),
    lock: LibraryLock = Depends(get_library_lock),
):
    # Re-planned rather than carried over from the preview: the preview
    # is a page a browser can sit on for an hour, and everything it
    # checked - the folders being on disk, the destination being free -
    # is about a filesystem that anything else can have changed since.
    # The library lock covers the re-plan too, for the same reason the
    # rename holds it across its own plan.
    with lock.held_by(lib_lock.MERGE, library_folders.one_library_of(conn, ids), packs=ids) as blocked_by:
        if blocked_by is not None:
            return _merge_form(
                request, session, conn, config,
                pack_ids=ids, folder_name=folder_name, category=category,
                error=lib_lock.busy_message(blocked_by),
            )
        try:
            plan = pack_merge.plan_hand_merge(conn, config, pack_ids=ids, category=category, folder_name=folder_name)
            result = pack_merge.apply_merge(conn, config, plan, merged_by=session["user_id"])
        except pack_merge.MergeRefused as e:
            return _merge_form(
                request, session, conn, config,
                pack_ids=ids, folder_name=folder_name, category=category, error=str(e),
            )
    # Spends the selection, like every other dock action that completes.
    # Reported: it did not, and merge is the one action where a stale
    # selection is guaranteed rather than possible - the packs it names
    # have just stopped existing, so the next click on the dock offered
    # to merge nothing at all.
    return RedirectResponse(selection_consumed(f"/packs/{result.pack_id}"), status_code=303)


def _category_form(
    request: Request,
    session,
    conn: sqlite3.Connection,
    *,
    pack_ids: list[int],
    category: str = "",
    error: str = "",
):
    rows = [row for row in (library_db.get_pack(conn, pack_id) for pack_id in pack_ids) if row is not None]
    return render(
        request,
        "admin/category.html",
        # See _merge_form: the selection can name a pack that has gone.
        {
            "packs": rows,
            "pack_ids": [row["id"] for row in rows],
            "categories": _categories_to_choose(conn),
            "vanished": len(set(pack_ids)) - len(rows),
            "category": category or _commonest_category([row["category"] or "" for row in rows]),
            "back": safe_back(request.query_params.get("back", "/packs")),
            "error": error,
            "user": session,
        },
    )


# --- Change technology... ---
#
# The dock's button between Change category... and Rename..., for one
# pack or many: the print technology a pack carries, which until now only
# `set-print-technology --pack-id` on the command line could change. One
# statement in one transaction, like Tag...: nothing on disk changes, so
# no preview, no library lock, and a pack in a library that cannot be
# written is changed like any other. A model's own technology is left
# alone, and still wins for that model.

#: What the page's three buttons post, and what each sets.
_TECHNOLOGIES = {"resin": "resin", "fdm": "fdm", "none": None}


def _technology_form(request: Request, session, conn: sqlite3.Connection, *, pack_ids: list[int]):
    """The selected packs with their technology, and the ids the
    selection names that are gone - deleted or merged away - handed back
    as stale so the dock's count stops including them, as Tag... does."""
    rows = library_db.selected_pack_rows(conn, pack_ids, include_hidden=True)
    shown = {row["id"] for row in rows}
    return render(
        request,
        "admin/technology.html",
        {
            "packs": rows,
            "pack_ids": sorted(shown),
            "stale": sorted({pack_id for pack_id in pack_ids if pack_id not in shown}),
            "back": safe_back(request.query_params.get("back", "/packs")),
            "user": session,
        },
    )


@router.get("/admin/packs/technology")
def change_technology_form(
    request: Request,
    ids: list[int] = Query(default=[]),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    return _technology_form(request, session, conn, pack_ids=ids)


@router.post("/admin/packs/technology")
def change_technology_apply(
    ids: list[int] = Form(default=[]),
    technology: str = Form(""),
    back: str = Form("/packs"),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Give every selected pack that still exists Resin, FDM or no
    technology, and go back to the list with the selection used up."""
    if technology not in _TECHNOLOGIES:
        raise HTTPException(status_code=400, detail="Choose Resin, FDM or None.")
    library_db.set_packs_print_technology(conn, ids, _TECHNOLOGIES[technology])
    return RedirectResponse(selection_consumed(safe_back(back)), status_code=303)


@router.get("/admin/packs/category")
def change_category_form(
    request: Request,
    ids: list[int] = Query(default=[]),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    return _category_form(request, session, conn, pack_ids=ids)


@router.post("/admin/packs/category/preview")
def change_category_preview(
    request: Request,
    ids: list[int] = Form(default=[]),
    category: str = Form(""),
    new_category: str = Form(""),
    back: str = Form("/packs"),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    config: Config = Depends(get_config),
):
    resolved = _resolve_category(category, new_category)
    try:
        plan = recategorize.plan_recategorize(conn, config, pack_ids=ids, category=resolved)
    except recategorize.RecategorizeRefused as e:
        return _category_form(request, session, conn, pack_ids=ids, category=resolved, error=str(e))
    return render(
        request,
        "admin/category_confirm.html",
        {"plan": plan, "pack_ids": list(ids), "back": safe_back(back), "user": session},
    )


@router.post("/admin/packs/category")
def change_category_apply(
    request: Request,
    ids: list[int] = Form(default=[]),
    category: str = Form(""),
    back: str = Form("/packs"),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    config: Config = Depends(get_config),
    lock: LibraryLock = Depends(get_library_lock),
):
    """Re-planned rather than carried over from the preview, for the same
    reason the merge re-plans: the preview is a page a browser can sit on
    for an hour, and everything it checked is about a filesystem anything
    else can have changed since."""
    with lock.held_by(lib_lock.RECATEGORIZE, library_folders.one_library_of(conn, ids), packs=ids) as blocked_by:
        if blocked_by is not None:
            return _category_form(
                request, session, conn, pack_ids=ids, category=category,
                error=lib_lock.busy_message(blocked_by),
            )
        try:
            plan = recategorize.plan_recategorize(conn, config, pack_ids=ids, category=category)
        except recategorize.RecategorizeRefused as e:
            return _category_form(request, session, conn, pack_ids=ids, category=category, error=str(e))
        result = recategorize.apply_recategorize(conn, config, plan)

    if not result.complete:
        # Something on disk refused. Rare, and alarming when it happens,
        # so it gets a page of its own rather than a count in a redirect
        # - and the selection is NOT spent, so the failures can be tried
        # again without re-ticking them.
        return render(
            request,
            "admin/category_result.html",
            {"result": result, "plan": plan, "back": safe_back(back), "user": session},
        )
    # Landing on the category just filled in is the cheapest possible
    # confirmation: the packs that moved are the page.
    #
    # No `sort` in the URL, deliberately: /packs then uses whatever this
    # session last chose. This link used to name `sort=name`, which was
    # free when nothing remembered a sort and would now silently
    # overwrite the reader's choice for the rest of the session - a
    # recategorization is not a request to re-sort the library.
    return RedirectResponse(selection_consumed(f"/packs?q={quote(f'in:"{result.category}"')}"), status_code=303)


# --- Moving folders out of a pack ---
#
# The pack page's Move to category...: the ticked top-level folders each
# become a pack of their own in the category chosen. Three steps, the
# category change's, in one pop-up: the choice, then what will happen,
# then the move. Each step answers an HX-Request with its fragment and
# anything else with a page of its own, so the same buttons work without
# JavaScript. The ids are folder NAMES.

#: The two answers to "keep the inherited tags?".
_KEEP_TAGS, _CLEAR_TAGS = "keep", "clear"


def _folders_template(request: Request, name: str) -> str:
    return f"partials/{name}.html" if request.headers.get("hx-request") else f"admin/{name}.html"


def _folder_moves_form(
    request: Request,
    session,
    conn: sqlite3.Connection,
    *,
    pack: sqlite3.Row,
    folders: list[str],
    category: str | None = None,
    tags: str = _KEEP_TAGS,
    error: str = "",
):
    offered = _categories_to_choose(conn)
    chosen = (pack["category"] or "") if category is None else category
    if is_unsorted(chosen):
        chosen = ""
    return render(
        request,
        _folders_template(request, "folder_moves_form"),
        {
            "pack": pack,
            "folders": list(dict.fromkeys(folders)),
            "categories": offered,
            # A name typed last time goes back into the box it was typed in.
            "category": chosen if chosen in offered else "",
            "new_category": "" if chosen in offered else chosen,
            "tags": [tag["name"] for tag in library_db.tags_for_pack(conn, pack["id"], user_id=None)],
            "keep_tags": tags != _CLEAR_TAGS,
            "error": error,
            "user": session,
        },
    )


@router.get("/packs/{pack_id}/move-folders")
def move_folders_form(
    pack_id: int,
    request: Request,
    ids: list[str] = Query(default=[]),
    category: str | None = Query(None),
    tags: str = Query(_KEEP_TAGS),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The choice: a category, or a new one, and whether the moved
    folders keep this pack's tags. Back from the next step lands here
    with what was chosen."""
    pack = _pack_or_404(conn, pack_id)
    return _folder_moves_form(request, session, conn, pack=pack, folders=ids, category=category, tags=tags)


@router.post("/packs/{pack_id}/move-folders/preview")
def move_folders_preview(
    pack_id: int,
    request: Request,
    ids: list[str] = Form(default=[]),
    category: str = Form(""),
    new_category: str = Form(""),
    tags: str = Form(_KEEP_TAGS),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    config: Config = Depends(get_config),
):
    """What will happen, worked out before anything moves: which folders
    move, which stay and why, and whether the pack is then removed."""
    pack = _pack_or_404(conn, pack_id)
    resolved = _resolve_category(category, new_category)
    try:
        plan = folder_moves.plan_folder_moves(
            conn, config, pack_id=pack_id, folders=ids, category=resolved, keep_tags=tags != _CLEAR_TAGS
        )
    except folder_moves.MoveRefused as e:
        return _folder_moves_form(
            request, session, conn, pack=pack, folders=ids, category=resolved, tags=tags, error=str(e)
        )
    return render(
        request,
        _folders_template(request, "folder_moves_confirm"),
        {
            "pack": pack,
            "plan": plan,
            # What a copy's delete takes, beside what keeps its files - a
            # delete shows what goes before it goes.
            "pictures": {
                copy.folder: (picture_in(conn, pack_id, copy.folder), picture_of(conn, copy.holder_id))
                for copy in plan.copies
            },
            "folders": list(dict.fromkeys(ids)),
            "tags_choice": _KEEP_TAGS if plan.keep_tags else _CLEAR_TAGS,
            "user": session,
        },
    )


@router.post("/packs/{pack_id}/move-folders")
def move_folders_apply(
    pack_id: int,
    request: Request,
    ids: list[str] = Form(default=[]),
    category: str = Form(""),
    tags: str = Form(_KEEP_TAGS),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    config: Config = Depends(get_config),
    lock: LibraryLock = Depends(get_library_lock),
):
    """Re-planned rather than carried over from the preview, as the
    category change re-plans: the preview is a pop-up a browser can sit
    on for an hour, and everything it checked is about a filesystem
    anything else can have changed since."""
    pack = _pack_or_404(conn, pack_id)

    def leave(*, folders: str = "", **said: str) -> RedirectResponse:
        # `folders=clear` stays in the address: it tells the page to let
        # go of the folders chosen, not something to say.
        return notices.redirect(
            request, f"/packs/{pack_id}" + (f"?{urlencode({'folders': folders})}" if folders else ""), **said
        )

    with lock.held_by(lib_lock.FOLDER_MOVES, pack["folder_id"], packs=(pack_id,)) as blocked_by:
        if blocked_by is not None:
            return leave(error=lib_lock.busy_message(blocked_by))
        try:
            plan = folder_moves.plan_folder_moves(
                conn, config, pack_id=pack_id, folders=ids, category=category, keep_tags=tags != _CLEAR_TAGS
            )
        except folder_moves.MoveRefused as e:
            return leave(error=str(e))
        result = folder_moves.apply_folder_moves(
            conn, config, plan, moved_by=session["user_id"], who=session["display_name"]
        )

    if not result.complete:
        # Something on disk refused: rare, and it gets a page of its own
        # naming what moved and what did not, as a category change's does.
        return render(
            request,
            "admin/folder_moves_result.html",
            {"pack": pack, "result": result, "moved": _moved_rows(conn, result), "user": session},
        )
    if result.host_removed:
        # The pack is gone; the category it was emptied into is the
        # confirmation, as it is for a category change.
        return RedirectResponse(f"/packs?q={quote(f'in:"{result.category}"')}", status_code=303)
    return leave(notice=_folder_moves_notice(pack, result), folders="clear")


def _moved_rows(conn: sqlite3.Connection, result: folder_moves.FolderMovesResult) -> list[sqlite3.Row]:
    return [row for _, pack_id in result.moved if (row := library_db.get_pack(conn, pack_id)) is not None]


def _folder_moves_notice(pack: sqlite3.Row, result: folder_moves.FolderMovesResult) -> str:
    """One line on the pack page after a move: what went where, and what
    stayed."""
    moved, deleted, kept = len(result.moved), len(result.deleted), len(result.kept)
    said = [f"{moved} folder{'' if moved == 1 else 's'} moved to {result.category}." if moved else ""]
    if deleted:
        said.append(f"{deleted} deleted, already in {result.category}.")
    if not moved and not deleted:
        said.append("Nothing moved.")
    if kept:
        said.append(f"{kept} stayed in this pack.")
    if result.host_stays:
        said.append(f"“{pack['display_name']}” stays: {result.host_stays}.")
    return " ".join(part for part in said if part)


@router.post("/packs/{pack_id}/delete")
def delete_pack(
    pack_id: int,
    request: Request,
    back: str = Form("/packs"),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    lock: LibraryLock = Depends(get_library_lock),
):
    """Deletes the pack and lands on `back`: the list the pack page was
    reached from, which base.html writes into the confirmation's form as
    it points "« Back to packs". Without JavaScript, the whole library."""
    pack = library_db.get_pack(conn, pack_id)
    if pack is None:
        raise HTTPException(status_code=404, detail="No such pack")

    def refuse(message: str) -> RedirectResponse:
        # Back to the pack, which still exists because nothing was
        # deleted, saying why (webui/notices.py). Deliberately not an
        # HTTPException, which would answer with raw JSON.
        return notices.redirect(request, f"/packs/{pack_id}", error=message)

    # Every attempt ends with one line in the deletions log, whatever the
    # outcome (omnichest3d/deletions.py): one that stopped part-way has
    # still removed files, and a refusal is why a pack is still there.
    who = session["display_name"]
    scope = pack["folder_id"]
    blocked_by = lock.take(lib_lock.DELETE, scope, packs=(pack_id,))
    if blocked_by is not None:
        deletions.log.warning(
            "%s could not delete %s: the library was busy (%s)", who, pack_deletion.what(pack), blocked_by
        )
        return refuse(lib_lock.busy_message(blocked_by))
    try:
        problem = pack_deletion.delete_pack(conn, config, pack, who)
    finally:
        lock.release(lib_lock.DELETE, scope)
    if problem is not None:
        return refuse(problem)
    return RedirectResponse(safe_back(back), status_code=303)
