"""Browse, search, pack detail, downloads, and favorite/wishlist toggling
(architecture.md, "The pack list"). No admin actions - those live in the
routes_admin_* modules."""

from __future__ import annotations

import logging
import os
import sqlite3
import string
from pathlib import Path, PurePosixPath
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse

from omnichest3d import access_problems, library_db, library_folders, orientation, previews_folder, settings, spoolman
from omnichest3d.config import RENDER_PEAK_RSS_RATIO, Config, mesh_size_weight, render_cost_bytes
from omnichest3d.constants import BROWSER_PLAYABLE_VIDEO_EXTS
from omnichest3d.execution import gone_packs, pack_file_deletion, plan_move, thumbnailing
from omnichest3d.paths import ensure_within
from omnichest3d.rendering import cad_mesh, encode, integrity
from omnichest3d.rendering.result import format_gb
from omnichest3d.report.render import format_size
from omnichest3d.webui import (
    colour_matches,
    downloads,
    file_checks,
    mesh_cache,
    mesh_export,
    model_selection,
    notices,
    pack_file_tabs,
    routes_filaments,
    routes_open,
    times_ago,
)
from omnichest3d.webui.admin_common import safe_back
from omnichest3d.webui.deps import (
    get_config,
    get_db,
    get_library_lock,
    get_pack_mover,
    page_number,
    require_admin,
    require_user,
    sees_hidden,
)
from omnichest3d.webui.http_cache import (
    IMAGE_CACHE_CONTROL,
    MESH_CACHE_CONTROL,
    cache_headers,
    client_already_has,
    not_modified,
    versioned,
)
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.library_lock import LibraryLock
from omnichest3d.webui.pack_mover import PackMover
from omnichest3d.webui.search_query import (
    ParsedQuery,
    extension_to_like,
    glob_to_like,
    exactly,
    parse_search_query,
    split_terms,
    term_matches,
    with_filter,
)
from omnichest3d.webui.templating import corrupted_title, render
from omnichest3d.webui.viewer import CORRUPTED_MESSAGE as CORRUPTED_VIEW
from omnichest3d.webui.viewer import judged_unpacked, unreadable_message
from omnichest3d.webui.viewer import viewer_state as _viewer_state

logger = logging.getLogger(__name__)

router = APIRouter(route_class=FormRoute)

PAGE_SIZE = 24

#: Rows per chunk when the pack list is drawn as a list. A row is a
#: thumbnail's height, so 24 of them are one screen, and the sentinel after
#: them would be on screen as the page loads and fire at once.
LIST_PAGE_SIZE = 50

#: Tag chips a list row draws before the rest go into its pop-up. An
#: upper bound, not a promise: the chips are clamped to two lines so the
#: row keeps the thumbnail's height, and the page hides what the clamp
#: would cut and counts it into +N (packs.html). Real tag names at 1280
#: px fit three.
LIST_TAGS_SHOWN = 5

#: The most pages one scrolled-in chunk of the pack list draws. Coming
#: back to a place in the list asks for every page the reader had
#: scrolled through as one chunk; past this many, the chunk ends with a
#: sentinel that asks for the rest as soon as it lands, so no one answer
#: is larger than twenty ordinary chunks (1,000 rows, 480 cards: about
#: 0.4 s and 2 MB on one library).
MAX_CHUNK_PAGES = 20

#: Model rows per chunk on the pack page. Larger than the pack list's 24
#: because a row is a row rather than a card with an image: the whole
#: first chunk of the biggest real pack is smaller than one screen of
#: that list used to be.
MODEL_PAGE_SIZE = 200

#: How many of a pack's corrupted models its page lists by name before
#: *and N more*, which bounds the block whatever a pack holds.
CORRUPTED_LISTED = 100

#: Said for `?upright=1` of a model found corrupted.
CORRUPTED_UPRIGHT = "This file is corrupted, so no upright copy is made. Download the file as it is."

#: What each preview suffix is served as. A dict rather than a call to
#: encode.image_media_type because this one is answered from the NAME -
#: the file is streamed by FileResponse and never read into memory here,
#: which is the point of it being a file.
_PREVIEW_MEDIA_TYPES = {".jpg": "image/jpeg", ".png": "image/png"}


def _pack_for(conn: sqlite3.Connection, pack_id: int, session) -> sqlite3.Row:
    """The pack, or the same 404 a pack that does not exist would give.

    Deliberately a 404 and not a 403: telling a viewer that a pack exists
    but is hidden from them gives away most of what hiding it was for.
    """
    pack = library_db.get_visible_pack(conn, pack_id, include_hidden=sees_hidden(session))
    if pack is None:
        raise HTTPException(status_code=404, detail="No such pack")
    return pack


@router.get("/")
def index(session=Depends(require_user)):
    """The pack list; for an admin in the middle of the setup, the step
    reached (webui/routes_setup.py)."""
    if session["setup_step"] and session["role"] == "admin":
        return RedirectResponse(f"/setup/{session['setup_step']}", status_code=303)
    return RedirectResponse("/packs", status_code=303)


def _pack_view(pack: sqlite3.Row, stats: sqlite3.Row, hidden_categories: frozenset[str] = frozenset()) -> dict:
    """No database access - `stats` is one row of library_db's
    pack_list_stats, fetched once for the whole page.

    This used to run four queries per pack, one of them a `SELECT *`
    over every model in the pack just to count them. A page of the
    library's 24 largest packs materialised 6,486 rows to print 24
    numbers."""
    thumb_model_id = stats["thumb_model_id"]
    # The pack's own image wins over a model's. That ordering is the
    # whole point of the cover: borrowing the lowest-id thumbnailed
    # model was always a placeholder (architecture.md, "Pack
    # covers"). has_cover is true only once the image has actually
    # been rendered, so a detected-but-unrendered cover falls back
    # rather than showing a broken image.
    #
    # preview_url is the same picture at full size, for the hover
    # preview. Both already have routes: the cover's original file
    # straight off disk, or the 1024 px PREVIEW_SIZE_PX render written
    # into _img_ at thumbnail time. Nothing fetches it until a pointer
    # actually rests on the card - see static/style.css and the hover
    # script in base.html - because the covers on a library of 1.2
    # million files run to a 6.7 MB tail and a page holds 24 of them.
    preview_video_url = None
    # Each address carries the moment its picture was drawn, so a cover
    # chosen again or a model drawn again is not shown from a browser's
    # week-long cache.
    if stats["has_cover"]:
        drawn_at = stats["cover_generated_at"]
        thumbnail_url = versioned(f"/packs/{pack['id']}/cover", drawn_at)
        preview_url = versioned(f"/packs/{pack['id']}/cover/full", drawn_at)
        # Offered only for what a browser will actually play. An .avi or
        # an .mpg still gets a poster and a cover; it just never gets a
        # <video>, and the panel shows the still exactly as it does for
        # an image cover. There is no control to grey out.
        video_path = stats["cover_video_path"]
        if video_path and video_path.rsplit(".", 1)[-1].lower() in BROWSER_PLAYABLE_VIDEO_EXTS:
            preview_video_url = versioned(f"/packs/{pack['id']}/cover/video", drawn_at)
    elif thumb_model_id:
        drawn_at = stats["thumb_generated_at"]
        thumbnail_url = versioned(f"/thumbnails/{thumb_model_id}", drawn_at)
        preview_url = versioned(f"/packs/{pack['id']}/preview/{thumb_model_id}", drawn_at)
    else:
        thumbnail_url = None
        preview_url = None
    return {
        "id": pack["id"],
        "display_name": pack["display_name"],
        "category": pack["category"],
        "hidden": bool(pack["hidden"]),
        # An admin sees hidden packs, so an admin has to be able to tell
        # WHY one is hidden - the two are undone in different places.
        "hidden_by_category": (pack["category"] or "").casefold() in hidden_categories,
        "preview_url": preview_url,
        "preview_video_url": preview_video_url,
        "print_technology": pack["print_technology"],
        "model_count": stats["model_count"],
        "thumbnail_url": thumbnail_url,
        "favorited": bool(stats["favorited"]),
        # Non-zero means the archive this pack came out of could not
        # deliver everything it listed (architecture.md, "Partial
        # extraction"). The card says so, because a pack that is
        # quietly incomplete is the one state nobody would think to
        # look for.
        "missing_file_count": stats["missing_file_count"],
        # How many of its models' files were found corrupted, for the
        # badge.
        "corrupted_count": stats["corrupted_count"],
        # The list view's columns. The grid draws none of them: it is for
        # pictures. NULL size is "not indexed yet", never 0 -
        # common.pack_size_sql.
        "size_bytes": stats["size_bytes"],
        "size_label": None if stats["size_bytes"] is None else format_size(stats["size_bytes"]),
        "added": pack["accepted_at"] or "",
        "wishlisted": bool(stats["wishlisted"]),
    }


#: How many of a pack's wished models its line's tooltip names.
WISHED_MODELS_NAMED = 10


def _wished_lines(wishes: library_db.PackWishes | None) -> list[dict]:
    """The card's lines saying who wished it: "Wished by Ana" for the
    pack itself, and "2 models wished by Ana" for wishes on its models,
    whose tooltip names the models as the page that was the wishlist
    listed them. Each tooltip starts with its line, which a narrow card
    can cut short. Nothing for a pack no wish touches."""
    if wishes is None:
        return []
    lines = []
    if wishes.pack_by:
        text = "Wished by " + ", ".join(wishes.pack_by)
        lines.append({"text": text, "title": text})
    if wishes.models:
        paths = list(dict.fromkeys(path for path, _ in wishes.models))
        names = sorted(dict.fromkeys(name for _, name in wishes.models), key=str.casefold)
        named = paths[:WISHED_MODELS_NAMED]
        if len(paths) > len(named):
            named.append(f"and {len(paths) - len(named)} more")
        text = f"{len(paths)} model{'' if len(paths) == 1 else 's'} wished by {', '.join(names)}"
        lines.append({"text": text, "title": "\n".join([text + ":", *named])})
    return lines


#: What the filter row offers for each key, as (value, label) pairs.
#: Chips rather than dropdowns because there are three of them at most
#: and a chip shows its state without being opened.
_TECHNOLOGY_CHIPS = (("resin", "Resin"), ("fdm", "FDM"), ("both", "Both"))
_PRINTED_CHIPS = (("successful", "Printed"), ("failed", "Failed"), ("none", "Not printed"))
#: Size is offered in the grid too, though a card never shows one (the
#: grid is for pictures) - as Date added is, which a card does not show
#: either. The order is the answer to "what is eating the array",
#: whichever way the packs are drawn.
_SORT_CHIPS = (
    ("name", "Name"),
    ("added", "Date added"),
    ("category", "Category"),
    ("models", "Models"),
    ("size", "Size"),
)


#: The View chips, (value, label). Grid first: it is what an account
#: that has never chosen sees.
_VIEW_CHIPS = (("grid", "Grid"), ("list", "List"))


def _list_url(
    q: str,
    sort: str | None = None,
    *,
    view: str | None = None,
    page: int = 1,
    chunk: bool = False,
    pages: int = 1,
) -> str:
    """A pack list URL. `sort` only for the two that need one: a sort chip,
    which is how a sort is CHOSEN, and a scrolled-in chunk, which must
    come in the order its page was drawn in (list_packs). Any other URL
    naming a sort would choose it again whenever it was followed - from a
    form drawn before the reader changed the order, or from history.

    `view` follows the same rule for the same reasons: the View chips,
    which choose it, and a chunk, which must be drawn as its page was.

    `pages`, a chunk's only: how many pages it draws, more than one only
    while a place in the list is put back."""
    params = {}
    if q:
        params["q"] = q
    if sort is not None:
        params["sort"] = sort
    if view is not None:
        params["view"] = view
    if page > 1:
        params["page"] = str(page)
    if chunk:
        params["chunk"] = "1"
        if pages > 1:
            params["pages"] = str(pages)
    return "/packs" + (f"?{urlencode(params)}" if params else "")


def _liked(term: library_db.Term) -> library_db.Term:
    """The same term with its text turned into a SQL LIKE pattern."""
    return library_db.Term(glob_to_like(term.text), term.negated)


def _packs_with_text(conn: sqlite3.Connection, parsed: ParsedQuery, user_id: int) -> list[int] | None:
    """The packs that every word of the search box fits, or None for a box
    without one.

    A bare term searches every field; the keyed lists are the same match
    narrowed to one of them (architecture.md, "Search"). glob_to_like turns the
    typed text into a LIKE pattern; the negation rides along beside it
    untouched, because whether a term is negated has nothing to do with how it
    is matched.
    """
    return library_db.packs_with_text(
        conn,
        user_id=user_id,
        any_terms=[_liked(term) for term in parsed.any_terms],
        name_terms=[_liked(term) for term in parsed.name_terms],
        tag_terms=[_liked(term) for term in parsed.tag_terms],
        model_terms=[_liked(term) for term in parsed.model_terms],
        file_terms=[_liked(term) for term in parsed.file_terms],
        ext_terms=[library_db.Term(extension_to_like(term.text), term.negated) for term in parsed.ext_terms],
    )


def _matched_tags(
    conn: sqlite3.Connection, rows, parsed, session, tags: dict[int, list[str]] | None = None
) -> list[list[str]]:
    """For each pack in a page of results, the visible tags a text term
    actually matched - and nothing when no term could have.

    Asked here rather than in SQL: the answer is wanted for 24 cards,
    the terms are already parsed, and search_packs returning it would
    mean every caller paying for a join none of the others want.
    """
    # Positive terms only: a NEGATED term is why a pack is here in spite
    # of its tags, never because of one, so there is nothing for it to
    # point at. `!canon` highlighting every tag that is not Canon would
    # be noise on every card.
    terms = [term.text for term in (*parsed.any_terms, *parsed.tag_terms) if not term.negated]
    if not terms or not rows:
        return [[] for _ in rows]
    # The list view has already asked, for every row; the grid asks here,
    # and only when a term could have matched.
    if tags is None:
        tags = library_db.tags_for_packs(conn, [row["id"] for row in rows], user_id=session["user_id"])
    return [
        [name for name in tags.get(row["id"], []) if any(term_matches(term, name) for term in terms)]
        for row in rows
    ]


@router.get("/packs")
def list_packs(
    request: Request,
    q: str = "",
    page: int = 1,
    # None means "no opinion in this URL", which is NOT the same as
    # asking for the default - see the resolution below.
    sort: str | None = None,
    # Set by the sentinel at the end of the grid, which asks for the
    # next chunk of cards rather than a whole page. The two differ in
    # what comes back, not in what is queried.
    chunk: int = 0,
    # "grid" or "list". Like `sort`, None means "no opinion in this URL":
    # only the View chips and a chunk carry one.
    view: str | None = None,
    # How many pages a chunk draws: one as the list is scrolled, every
    # page the reader had scrolled through when packs.html puts their
    # place in the list back, or draws the list again where the reader is. A
    # whole page draws one whatever this says.
    pages: int = 1,
    # The one control that cannot be a link, because there can be 59 of
    # them: the category <select> submits its own parameter, and this
    # folds it into `q` and redirects, so the canonical URL and the
    # search box never disagree about what is being filtered.
    category: str | None = None,
    # The Library dropdown beside it, folded into `library:` the same
    # way.
    library: str | None = None,
    # And the Preview dropdown after Category, folded into `preview:` -
    # "yes", "no", or empty for with or without.
    preview: str | None = None,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
    mover: PackMover = Depends(get_pack_mover),
):
    # Before the packs are looked up: one that moves meanwhile is news to
    # this page (base.html).
    moved_mark = mover.moved.mark
    # The sort is the session's: the last change of it holds for the rest
    # of the session, however the user comes back to the main page.
    #
    # ONE thing chooses it: a sort chip, the only link that names a sort.
    # The choice is kept on the session row, so it survives a restart and
    # ends with a logout. Everything else the list draws leaves `sort` out
    # (_list_url) and gets the session's - which is what stops a search box
    # or a dock return address drawn BEFORE the choice, or an old page in
    # the browser's history, from carrying the old order back in.
    #
    # A chosen sort is not left in the URL either - a redirect without it,
    # or for htmx the same URL put in place of the current one - so going
    # Back never makes the choice again, and the chip adds no step to it.
    remembered = library_db.normalize_sort(session["sort"] or library_db.DEFAULT_SORT)
    chose = sort is not None and not chunk
    if sort is None:
        sort = remembered
    else:
        # Normalized before it is kept: a nonsense key from a stale
        # bookmark must not stick while the list shows the default order.
        # A chunk's sort is only the order its page was drawn in.
        sort = library_db.normalize_sort(sort)
        if chose and sort != session["sort"]:
            library_db.set_session_sort(conn, session["token_hash"], sort)
    # The layout is the ACCOUNT's, and it travels exactly as the sort
    # does: the View chips choose it and are the only links that name
    # one, a chosen view leaves the address the same way a chosen sort
    # does, and a chunk is drawn as its page was - another tab may have
    # switched since, and rows appended to a grid is the failure that
    # prevents. A value that is neither is ignored, as a stale bookmark's
    # sort is.
    stored_view = session["pack_view"] or library_db.PACK_VIEWS[0]
    chose_view = view is not None and not chunk
    if view not in library_db.PACK_VIEWS:
        view = stored_view
    elif chose_view and view != stored_view:
        library_db.set_pack_view(conn, session["user_id"], view)
    if category is not None:
        return RedirectResponse(_list_url(with_filter(q, "in", exactly(category) or None)), status_code=303)
    if library is not None:
        return RedirectResponse(_list_url(with_filter(q, "library", exactly(library) or None)), status_code=303)
    if preview is not None:
        return RedirectResponse(_list_url(with_filter(q, "preview", preview or None)), status_code=303)
    htmx = bool(request.headers.get("hx-request"))
    if (chose or chose_view) and not htmx:
        return RedirectResponse(_list_url(q), status_code=303)
    as_list = view == "list"
    page_size = LIST_PAGE_SIZE if as_list else PAGE_SIZE
    page = page_number(page, page_size)
    # At most MAX_CHUNK_PAGES now; the sentinel after them asks for the
    # rest as it lands (`next_now`), so a place forty pages down comes
    # back in two answers rather than one of forty pages.
    pages = max(pages, 1) if chunk or htmx else 1
    drawn = min(pages, MAX_CHUNK_PAGES)

    parsed = parse_search_query(q)
    filters = {
        "found": _packs_with_text(conn, parsed, session["user_id"]),
        "technologies": parsed.technologies,
        "statuses": parsed.statuses,
        # Tri-state, passed straight through: parse_search_query already
        # distinguishes fav:no (False) from no fav: filter at all (None),
        # and flattening the two here would lose it.
        "favorite": parsed.favorite,
        "wishlist": parsed.wishlist,
        "preview": parsed.preview,
        "has_models": parsed.has_models,
        "corrupted": parsed.corrupted,
        "tagged": parsed.tagged,
        "user_id": session["user_id"],
        "categories": parsed.categories,
        "libraries": parsed.libraries,
        "starts": parsed.starts,
        # Never skipped by a facet, unlike the two above: the list, the
        # category dropdown and the A-Z counts all have to agree about
        # what this session may see, or the numbers give away what the
        # list does not show.
        "include_hidden": sees_hidden(session),
    }

    # One row more than fits, which is how the sentinel knows whether to
    # ask for another chunk. Cheaper than a second COUNT, and it stays
    # right when the underlying set changes between chunks.
    rows, total = library_db.search_packs(
        conn,
        **filters,
        sort=sort,
        limit=page_size * drawn + 1,
        offset=(page - 1) * page_size,
        include_total=not chunk,
    )
    has_more = len(rows) > page_size * drawn
    rows = rows[: page_size * drawn]

    stats = library_db.pack_list_stats(conn, [pack["id"] for pack in rows], session["user_id"])
    # Only an admin is ever shown one, so only an admin pays for the
    # lookup - and it is one read of a table with a handful of rows.
    hidden_categories = (
        frozenset(name.casefold() for name in library_db.list_hidden_categories(conn))
        if sees_hidden(session)
        else frozenset()
    )
    packs = [_pack_view(pack, stats[pack["id"]], hidden_categories) for pack in rows]
    # Why a card is in these results, when the reason is a tag. A bare
    # term matches tags, and tags are pack-level chips on the pack page
    # rather than on the cards - so without this a search for `Canon`
    # returns two hundred packs with nothing on them that says the word.
    # Only the tags that MATCHED are drawn, so an ordinary name search
    # leaves the cards exactly as they were.
    #
    # The list shows every visible tag, the matched ones first, so they
    # are among the few drawn before the pop-up - one query for the page.
    tags = (
        library_db.tags_for_packs(conn, [row["id"] for row in rows], user_id=session["user_id"])
        if as_list
        else None
    )
    for pack, matched in zip(packs, _matched_tags(conn, rows, parsed, session, tags), strict=True):
        pack["matched_tags"] = matched
        if tags is not None:
            pack["tags"] = matched + [name for name in tags.get(pack["id"], []) if name not in matched]
    # Who wished each pack, while the list is the wishlist: it is shared,
    # so the household reads who wants what, as the page that was the
    # wishlist said it. A line, as the matched tags above are, and only
    # under the filter - Packs is left as it was.
    if parsed.wishlist:
        wishes = library_db.wishes_for_packs(conn, [row["id"] for row in rows])
        for pack in packs:
            pack["wished"] = _wished_lines(wishes.get(pack["id"]))
    # The dock greys its folder movers for a selection holding a pack in a
    # library that cannot be written, and says why: each card's tick
    # carries its library's sentence.
    if session["role"] == "admin":
        browse_only = _browse_only_libraries(conn)
        away = _away_libraries(conn)
        in_review = library_db.library_folders_in_review(conn)
        not_ready = library_db.library_folders_not_ready(conn)
        for pack, row in zip(packs, rows, strict=True):
            pack["write_refusal"] = browse_only.get(row["folder_id"])
            # Hidden from viewers with its library, and badged for an admin,
            # as while its first reading waits for review.
            pack["library_away"] = away.get(row["folder_id"])
            pack["library_in_review"] = row["folder_id"] in in_review
            pack["library_not_ready"] = row["folder_id"] in not_ready
            pack["folder_gone"] = _folder_gone(row)

    context = {
        "packs": packs,
        "total": total,
        "page": page,
        "has_more": has_more,
        "next_url": (
            _list_url(q, sort, view=view, page=page + drawn, chunk=True, pages=pages - drawn)
            if has_more
            else None
        ),
        # The sentinel asks as it lands rather than when it is scrolled to:
        # pages of a place being put back are still to come.
        "next_now": has_more and pages > drawn,
        "next_page_url": _list_url(q, page=page + drawn) if has_more else None,
        # How many packs a page holds, for packs.html to count the pages
        # drawn when the reader leaves.
        "page_size": page_size,
        "q": q,
        "sort": sort,
        "view": view,
        "tags_shown": LIST_TAGS_SHOWN,
        # Where a dock action returns to. Carried through the form rather
        # than read from Referer, which a browser may withhold and which
        # a full-page action loses anyway. The dock is outside what a
        # filter swaps, so this is only right for the page as it was
        # loaded; packs.html puts the current address in at submit.
        "list_url": _list_url(q),
        "unrecognized": parsed.unrecognized,
        # The dock's Move to library….
        "several_libraries": session["role"] == "admin" and plan_move.several_libraries(conn),
        "moved_mark": moved_mark,
        "user": session,
    }

    if chunk:
        # Just the cards or rows and the next sentinel: htmx swaps this in
        # place of the sentinel that asked for it, so it lands inside the
        # grid or the table body it came from.
        return render(request, "partials/pack_rows.html" if as_list else "partials/pack_cards.html", context)

    # Facets are for the filter row, which only the full renders draw.
    facets = library_db.pack_facet_counts(conn, **filters)
    context |= {
        "facets": facets,
        "library_options": _library_options(conn, session, facets),
        "parsed": parsed,
        "link": lambda key, value: _list_url(with_filter(q, key, value)),
        "sort_link": lambda key: _list_url(q, f"-{key}" if sort == key else key),
        "view_link": lambda value: _list_url(q, view=value),
        "view_chips": _VIEW_CHIPS,
        "letters": [
            (letter, facets.letters.get(letter, 0))
            for letter in [*string.ascii_uppercase, library_db.OTHER_INITIALS]
        ],
        "technology_chips": _TECHNOLOGY_CHIPS,
        "printed_chips": _PRINTED_CHIPS,
        "sort_chips": _SORT_CHIPS,
    }
    # partials/library.html, NOT the results alone: the swap target is
    # #library, which holds the filter row AND the results. Returning
    # only the results replaces the whole region with half of it, and
    # the filter row vanishes on the first click - reported, and the
    # reason it survived the tests is that every one of them asked for a
    # filter as a plain GET, which renders the full page.
    response = render(request, "partials/library.html" if htmx else "packs.html", context)
    if chose or chose_view:
        # The chip's own URL names the sort or the view; the address bar
        # keeps the rest.
        response.headers["HX-Replace-Url"] = _list_url(q)
    return response


# Declared before /packs/{pack_id}, and it has to be: that route matches
# any second segment, "selection" included, and would answer this with a
# 422 for not being a number.
@router.get("/packs/selection")
def show_selection(
    request: Request,
    ids: list[int] = Query(default=[]),
    back: str = Query("/packs"),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The dock's Show: which packs the selection holds and where each one
    is. A selection is built across categories and survives every filter,
    so the dock's count was all it said about them. By category, then name
    - "where" is the question - with a link to each pack and to each
    category's list, and a button per row that takes that pack out of the
    selection (base.html, data-selection-remove).

    Opened in a pop-up over the list (data-fetch-modal on the dock's
    button), so an HX-Request is answered with the fragment alone.
    Without JavaScript the button is a GET to this page, whole, listing
    what is ticked on the page it came from.

    Ids that name no pack this account can see - deleted, merged away, or
    hidden from a viewer - are handed back as stale, and base.html takes
    them out of the selection, so the dock's count stops including them."""
    rows = library_db.selected_pack_rows(conn, ids, include_hidden=sees_hidden(session), order="category")
    shown = {row["id"] for row in rows}
    template = "partials/selection_view.html" if request.headers.get("hx-request") else "selection.html"
    return render(
        request,
        template,
        {
            "packs": [
                {"row": row, "category_url": _list_url(with_filter("", "in", exactly(row["category"] or "") or None))}
                for row in rows
            ],
            "stale": sorted({pack_id for pack_id in ids if pack_id not in shown}),
            "back": safe_back(back),
            "user": session,
        },
    )


def _pack_url(
    pack_id: int,
    q: str,
    folder: str | None,
    *,
    tab: str = "",
    page: int = 1,
    chunk: bool = False,
    edit: int = 0,
    open_menu: int = 0,
) -> str:
    """Every link back into one pack page, built in one place so the
    sentinel's `chunk` URL and the no-JS pager's page URL cannot drift
    apart about what is being filtered.

    `folder=None` is the whole pack and `folder=""` is the pack's own
    top level, which are different questions - so the parameter is
    present-and-empty for the second, and absent for the first.
    """
    params: list[tuple[str, str]] = []
    if tab:
        params.append(("tab", tab))
    if q:
        params.append(("q", q))
    if folder is not None:
        params.append(("folder", folder))
    if page > 1:
        params.append(("page", str(page)))
    if chunk:
        params.append(("chunk", "1"))
    if edit:
        params.append(("edit", str(edit)))
    if open_menu:
        params.append(("open", str(open_menu)))
    query = urlencode(params)
    return f"/packs/{pack_id}?{query}" if query else f"/packs/{pack_id}"


def _row_context(
    request: Request,
    pack,
    q: str,
    folder: str | None,
    edit: int,
    printers,
    *,
    opening: int = 0,
    offer: routes_open.OpenOffer | None = None,
    drawing: frozenset[int] = frozenset(),
) -> dict:
    """Everything a model row needs to draw itself, whichever of the
    four templates is doing the drawing - the full page, a filtered
    swap, a scrolled chunk, or one row on its own.

    `drawing`: the pack's models the thumbnails running now will draw
    (_drawing_now), whose cells ask for themselves until they are.

    In one place because a row rendered by the chunk route and the same
    row rendered by the edit route have to agree about the view they are
    in: a chunk that forgot the folder would give every Edit link in it
    a URL back to the unfiltered pack.

    `config` comes from the app rather than a parameter so the two call
    sites do not have to thread it through: `viewer_state` decides, per
    row, whether the "3D" link is offered, warned or greyed, and it must
    be a pure function of the row and the config - 200 rows a chunk, no
    I/O.
    """
    config = request.app.state.config
    return {
        "pack": pack,
        "q": q,
        "folder": folder,
        "editing": edit,
        # The row whose "Open in ..." menu is open, and what that menu
        # may offer (architecture.md, "The helper relay"). `offer` is
        # resolved once per request by the caller for the same reason
        # `viewer_state` is pure: 200 rows a chunk, no I/O.
        "opening": opening,
        "offer": offer,
        "printers": printers,
        "view_url": lambda model_id: f"/packs/{pack['id']}/models/{model_id}/view",
        "mesh_url": lambda model_id: f"/packs/{pack['id']}/models/{model_id}/mesh.stl",
        # Every row is search.list_models_for_pack's, which reads the
        # badge's verdict beside it: no query per row.
        "viewer_state": lambda model: _viewer_state(model, config, corrupted=model["corrupted_kind"] is not None),
        "edit_url": lambda model_id: (
            f"{_pack_url(pack['id'], q, folder, edit=model_id)}#model-{model_id}"
        ),
        "row_url": lambda model_id: (
            f"/packs/{pack['id']}/models/{model_id}/edit{_carry(q, folder)}"
        ),
        "open_url": lambda model_id: (
            f"/packs/{pack['id']}/models/{model_id}/open-menu{_carry(q, folder)}"
        ),
        "close_url": lambda model_id: (
            f"/packs/{pack['id']}/models/{model_id}/open-menu{_carry(q, folder, close='1')}"
        ),
        "open_link_url": lambda model_id: (
            f"{_pack_url(pack['id'], q, folder, open_menu=model_id)}#model-{model_id}"
        ),
        "close_link_url": lambda model_id: (
            f"{_pack_url(pack['id'], q, folder)}#model-{model_id}"
        ),
        "drawing": drawing,
        "thumb_url": lambda model_id: f"/packs/{pack['id']}/models/{model_id}/thumb",
    }


def _drawing_now(request: Request, conn: sqlite3.Connection, pack) -> frozenset[int]:
    """The pack's models the thumbnails running now will draw: their
    cells on the pack page ask for themselves every few seconds and show
    the thumbnail once it is stored. None while no backfill runs, or
    while the pack's library's thumbnails are paused or wait for its
    review - a running backfill never reaches those - so a cell asks only
    while its picture is on its way. One query for the pack, not one a
    row."""
    job = request.app.state.thumbnail_backfill_jobs.current
    if job is None or job.status != "running":
        return frozenset()
    if all(library.id != pack["folder_id"] for library in library_folders.to_render(conn)):
        return frozenset()
    return frozenset(
        library_db.pack_models_to_draw(
            conn, pack["id"], tuple(sorted(thumbnailing.RENDERABLE_EXTS)), drawing=thumbnailing.DRAWING_VERSION
        )
    )


def _carry(q: str, folder: str | None, **extra: str) -> str:
    """The current view as a query string, for the row endpoints - which
    need it to render an Edit link and to redirect a no-JS save back to
    where the row was found. `extra` is for a row endpoint's own flags."""
    params = [("q", q)] if q else []
    if folder is not None:
        params.append(("folder", folder))
    params.extend(extra.items())
    return "?" + urlencode(params) if params else ""


def _model_in_pack(conn: sqlite3.Connection, pack_id: int, model_id: int, session) -> sqlite3.Row:
    """The model, or the 404 a model in another pack gets - checked
    before the pack, so a probe cannot learn which packs exist by the
    order the checks fail in."""
    model = library_db.get_model(conn, model_id)
    if model is None or model["pack_id"] != pack_id:
        raise HTTPException(status_code=404, detail="No such model")
    _pack_for(conn, pack_id, session)
    return model


def _printer_id_value(conn: sqlite3.Connection, printer_id: str) -> int | None:
    if not printer_id:
        return None
    try:
        value = int(printer_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid printer_id") from None
    if library_db.get_printer(conn, value) is None:
        raise HTTPException(status_code=400, detail="No such printer")
    return value


def _render_row(
    request: Request,
    conn: sqlite3.Connection,
    pack_id: int,
    model_id: int,
    q: str,
    folder: str | None,
    session,
    *,
    editing: int,
    opening: int = 0,
):
    """One row, re-read so it shows what was actually stored rather than
    what was posted."""
    pack = library_db.get_visible_pack(conn, pack_id, include_hidden=sees_hidden(session))
    rows = library_db.list_models_with_marks(conn, pack_id, session["user_id"], include_hidden=sees_hidden(session))
    model = next((row for row in rows if row["id"] == model_id), None)
    if pack is None or model is None:
        raise HTTPException(status_code=404, detail="No such model")
    offer = routes_open.open_offer(request, conn, session, pack)
    context = _row_context(
        request,
        pack,
        q,
        folder,
        editing,
        library_db.list_printers(conn),
        opening=opening,
        offer=offer,
        drawing=_drawing_now(request, conn, pack),
    ) | {
        "models": [model],
        "next_url": None,
        "user": session,
        **_colours_context(conn, pack_id, folder, [model]),
    }
    return render(request, "partials/model_rows.html", context)


def _colours_context(conn: sqlite3.Connection, pack_id: int, folder: str | None, models) -> dict:
    """Whether the rows draw the colour column, the same for every chunk
    and every row of the folder shown, and the colours of the models in
    hand."""
    column = library_db.colours_in_folder(conn, pack_id, folder)
    return {
        "colours_column": column,
        "colours_of": library_db.colours_of_models(conn, [model["id"] for model in models]) if column else {},
    }


def _saved(
    request: Request,
    conn: sqlite3.Connection,
    pack_id: int,
    model_id: int,
    q: str,
    folder: str | None,
    session,
    field: str,
):
    """What one self-saving control answers with.

    With htmx, that control and nothing else - the standing rule is that
    saving one field must never re-render the ones beside it, and the
    row comes back whole only when the whole page does. `field` is the
    last part of the route the control posted to, which is also what
    partials/model_row.html's `field` macro dispatches on. Without htmx,
    the redirect the form has always produced, back to the view the row
    was found in.

    It used to answer with the whole row while the form targeted the
    cell, which swapped one <td> for a <tr>'s worth of cells: the row
    grew another copy of every column per change.
    """
    if request.headers.get("hx-request"):
        return _render_field(request, conn, pack_id, model_id, q, folder, session, field)
    return RedirectResponse(f"/packs/{pack_id}{_carry(q, folder)}", status_code=303)


def _render_field(
    request: Request,
    conn: sqlite3.Connection,
    pack_id: int,
    model_id: int,
    q: str,
    folder: str | None,
    session,
    field: str,
):
    """One self-saving control, re-read so it shows what was actually
    stored rather than what was posted.

    Deliberately not `_render_row`'s query: this reads one model rather
    than the pack's models with their marks, because a control needs the
    three columns it can set and nothing the rest of the row draws.
    """
    pack = _pack_for(conn, pack_id, session)
    model = library_db.get_model(conn, model_id)
    if model is None:
        raise HTTPException(status_code=404, detail="No such model")
    return render(
        request,
        "partials/model_field.html",
        {
            "pack": pack,
            "model": model,
            "field": field,
            "q": q,
            "folder": folder,
            "printers": library_db.list_printers(conn),
        },
    )


def _folder_crumbs(folder: str | None) -> list[tuple[str, str | None]]:
    """(label, folder) for the trail back to the pack root, root first.

    The root's folder is None rather than "" so it produces a URL with
    no `folder=` at all - the pack page and "the pack's own top level"
    are the same view, and two URLs for it would be two pages to keep
    agreeing with each other.
    """
    crumbs: list[tuple[str, str | None]] = [("All folders", None)]
    if folder:
        walked = ""
        for part in folder.split("/"):
            walked = f"{walked}/{part}" if walked else part
            crumbs.append((part, walked))
    return crumbs


@router.get("/packs/{pack_id}")
def pack_detail(
    pack_id: int,
    request: Request,
    # The pack's own search box: free text, no key grammar, matched
    # against each model's whole relative path (a pack can hold
    # thousands of models, too many to scroll through).
    q: str = "",
    # Which of the pack's lists: one of FILE_TABS (webui/pack_file_tabs.py),
    # or anything else for its models.
    tab: str = "",
    # One folder of the pack, exactly. Absent is the whole pack;
    # present-and-empty is the pack's own top level.
    folder: str | None = None,
    page: int = 1,
    # Set by the sentinel at the end of the table, which asks for the
    # next chunk of rows rather than a whole page - the same pattern the
    # pack list uses, and deliberately not a second mechanism.
    chunk: int = 0,
    # One row rendered with its controls open. Carried in the URL so the
    # Edit link is a real link with JavaScript off, and so a full-page
    # save can come back to the row it saved.
    edit: int = 0,
    # One row with its "Open in ..." menu open, carried in the URL for
    # the same reason `edit` is: the Open link has to be a real link
    # with JavaScript off. Aliased because `open` is a builtin.
    open_menu: int = Query(0, alias="open"),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
    mover: PackMover = Depends(get_pack_mover),
):
    moved_mark = mover.moved.mark
    # What the press that brought the person here said
    # (webui/notices.py), once: no longer in the address.
    said = notices.taken(request)
    error = said.get("error", "")
    notice = said.get("notice", "")
    pack = library_db.get_visible_pack(conn, pack_id, include_hidden=sees_hidden(session))
    if pack is None:
        raise HTTPException(status_code=404, detail="No such pack")

    # Why its library is away and why its folder is gone, for an admin's
    # badges; a viewer is shown no such pack. A pack marked gone is looked
    # for as its page opens, where its library is there to look in.
    library_away = folder_gone = None
    if session["role"] == "admin":
        library_away = _away_libraries(conn).get(pack["folder_id"])
        if pack["missing_since"] and (library_away or not gone_packs.found_again(conn, pack)):
            folder_gone = _folder_gone(pack)

    terms = [glob_to_like(term) for term in split_terms(q)]
    # A pack that has no such files has no such tab: its address, kept from
    # before, shows the models.
    file_tab = next((each for each in pack_file_tabs.FILE_TABS if each.name == tab), None)
    if file_tab is not None and not library_db.count_files_of_kind(conn, pack_id, file_tab.kind):
        file_tab = None
    tab = file_tab.name if file_tab else ""
    page_size = pack_file_tabs.PAGE_SIZE if file_tab else MODEL_PAGE_SIZE
    page = page_number(page, page_size)
    # One row more than fits, which is how the sentinel knows whether to
    # ask for another chunk - cheaper than a second COUNT, and right even
    # when the underlying set changes between chunks.
    window = {"name_terms": terms, "folder": folder, "limit": page_size + 1, "offset": (page - 1) * page_size}
    if file_tab:
        rows = library_db.list_files_of_kind(conn, pack_id, file_tab.kind, **window)
    else:
        rows = library_db.list_models_with_marks(
            conn, pack_id, session["user_id"], include_hidden=sees_hidden(session), **window
        )
    has_more = len(rows) > page_size
    rows = rows[:page_size]

    context = _row_context(
        request,
        pack,
        q,
        folder,
        edit,
        library_db.list_printers(conn),
        opening=open_menu,
        offer=routes_open.open_offer(request, conn, session, pack),
        drawing=frozenset() if file_tab else _drawing_now(request, conn, pack),
    ) | {
        "file_tab": file_tab,
        "page": page,
        "next_url": _pack_url(pack_id, q, folder, tab=tab, page=page + 1, chunk=True) if has_more else None,
        "next_page_url": _pack_url(pack_id, q, folder, tab=tab, page=page + 1) if has_more else None,
        "user": session,
    }
    if file_tab:
        context["files"] = file_tab.listed(pack_id, rows)
    else:
        context |= {"models": rows, **_colours_context(conn, pack_id, folder, rows)}
    if chunk:
        # Just the rows and the next sentinel: htmx swaps this in place
        # of the sentinel row that asked for it, so it lands inside the
        # table body.
        return render(request, "partials/pack_file_rows.html" if file_tab else "partials/model_rows.html", context)

    # Two counts, and they answer different questions: how many the
    # filter leaves, and how many the pack holds. Both are their own
    # query now - the rows arrive a chunk at a time, so counting the ones
    # on screen would count the chunk.
    model_total = library_db.count_models(conn, pack_id)
    filtered = bool(terms) or folder is not None
    tabs = [
        {
            "label": "Models",
            "url": _pack_url(pack_id, q, folder),
            "selected": file_tab is None,
            "matching": library_db.count_models(conn, pack_id, name_terms=terms, folder=folder),
            "total": model_total,
        }
    ]
    for each in pack_file_tabs.FILE_TABS:
        if held := library_db.count_files_of_kind(conn, pack_id, each.kind):
            left = library_db.count_files_of_kind(conn, pack_id, each.kind, terms, folder) if filtered else held
            tabs.append({
                "label": each.label,
                "url": _pack_url(pack_id, q, folder, tab=each.name),
                "selected": each is file_tab,
                "matching": left,
                "total": held,
            })
    if file_tab:
        children = library_db.folders_of_kind(conn, pack_id, file_tab.kind, folder)
    else:
        children, _files_here = library_db.folder_children(conn, pack_id, folder)
    context |= {
        "tabs": tabs,
        "list_template": "partials/pack_file_list.html" if file_tab else "partials/model_list.html",
        # How many the tab holds without the search.
        "total": next(each["total"] for each in tabs if each["selected"]),
        "model_total": model_total,
        "folder_children": children,
        # Delete this folder... only for a folder spelt as this page spells
        # one, holding something the library knows of.
        "folder_deletable": bool(folder)
        and session["role"] == "admin"
        and pack_file_deletion.offers_folder(conn, pack_id, folder),
        # Pack root, then one entry per path component - each of them a
        # folder in its own right, so the way back up is the same link
        # the way down was.
        "crumbs": _folder_crumbs(folder),
        "folder_url": lambda f: _pack_url(pack_id, q, f, tab=tab),
        "clear_search_url": _pack_url(pack_id, "", folder, tab=tab),
        # A pack in a library that cannot be written - read-only, not there,
        # set aside - is browse-only: its folder movers give way to the
        # sentence. This hot page asks the share only about a library
        # already known not to be writable (library_folders.refusal, ask="if
        # refused"); each writer asks again when pressed. Here, before the
        # swap below, because the folder boxes are inside what a folder
        # click swaps.
        "write_refusal": _browse_only(conn, pack) if session["role"] == "admin" else None,
        # The selection bar's limits.
        "zip_max": pack_file_tabs.MAX_ZIP if file_tab else model_selection.MAX_ZIP,
        "open_max": model_selection.MAX_OPEN,
        "delete_max": model_selection.MAX_DELETE,
    }
    # The counts and the rows swap together: a count is computed under the
    # filter, so a swap that replaced only the table would leave a number
    # describing a set that is no longer on screen. A click on a tab takes the
    # selection bar too, which is not the same on both.
    if request.headers.get("hx-request"):
        whole = request.headers.get("hx-target") == "pack-files"
        return render(request, "partials/pack_files.html" if whole else context["list_template"], context)

    pack_favorited, pack_wishlisted = library_db.pack_marks_for_user(conn, pack_id, session["user_id"])
    preview_model_id = library_db.get_first_thumbnailed_model_id(conn, pack_id)
    cover_drawn_at = library_db.get_pack_cover_generated_at(conn, pack_id)
    context |= {
        # The hero preview used to be models[0] unconditionally, which
        # breaks whenever the alphabetically-first model is one no
        # renderer handles (a step or a scad) - it has no preview AND
        # no thumbnail to fall back to.
        "preview_model_id": preview_model_id,
        # The pack's own image, when it has one and it has been
        # rendered. Same precedence as the card in _pack_view. Each with
        # the moment it was drawn, for its address.
        "has_cover": cover_drawn_at is not None,
        "cover_drawn_at": cover_drawn_at,
        "preview_drawn_at": None
        if preview_model_id is None
        else library_db.get_thumbnail_generated_at(conn, preview_model_id),
        "missing_files": library_db.list_pack_missing_files(conn, pack_id),
        "corrupted": _corrupted_context(conn, pack_id),
        "pack_favorited": pack_favorited,
        "pack_wishlisted": pack_wishlisted,
        **_tag_context(conn, pack_id, session),
        "pack_library": _pack_library(conn, pack, session),
        "moved_mark": moved_mark,
        "library_away": library_away,
        "folder_gone": folder_gone,
        "library_in_review": session["role"] == "admin"
        and pack["folder_id"] in library_db.library_folders_in_review(conn),
        "library_not_ready": session["role"] == "admin"
        and pack["folder_id"] in library_db.library_folders_not_ready(conn),
        "error": error,
        "notice": notice if session["role"] == "admin" else "",
    }
    return render(request, "pack_detail.html", context)


def _corrupted_context(conn: sqlite3.Connection, pack_id: int) -> dict:
    """The pack page's Corrupted block: how many of its models were found
    corrupted, and the first CORRUPTED_LISTED by path, each with how and a
    link to its row in the folder that holds it - a pack of 2,049 models
    paged 200 at a time is no place to look for two."""
    total, rows = library_db.corrupted_models(conn, pack_id, CORRUPTED_LISTED)
    return {
        "total": total,
        "models": [
            {
                "path": row["relative_path"],
                "title": corrupted_title(row["kind"], row["detail"]),
                "url": f"{_pack_url(pack_id, '', row['relative_path'].rpartition('/')[0])}#model-{row['id']}",
            }
            for row in rows
        ],
    }


def _tag_context(conn: sqlite3.Connection, pack_id: int, session) -> dict:
    """What the pack page's tag block draws.

    `hidden` comes back as well as `visible`, because the ghost chip that
    restores a hidden tag is the only way back from a suppression - one
    nobody can see is one nobody can undo (architecture.md, "Print
    technology, printed status, marks").

    The vocabulary feeds a `<datalist>`, which is what fights sprawl
    here: the box offers what already exists so the common case is
    picking a name rather than re-typing it, and minting a new one stays
    possible because that is the whole point of letting a viewer tag at
    all. A datalist and not a <select>: the list is open-ended, and this
    WebUI has form about rendering every option of a long list into a
    page (79,874 <option>s and 76 MB).
    """
    rows = library_db.tags_for_pack(conn, pack_id, user_id=session["user_id"])
    return {
        "pack_tags": [row for row in rows if not row["hidden"]],
        "hidden_pack_tags": [row for row in rows if row["hidden"]],
        "tag_vocabulary": library_db.tag_names(conn),
    }


def _tag_block(request: Request, conn: sqlite3.Connection, pack_id: int, session, error: str = ""):
    """What every tag control answers with: the tag block and nothing
    else.

    The standing rule for a self-saving control: saving one thing
    re-renders that thing, never the page around it. Without htmx it is
    the redirect the form has always produced.
    """
    if request.headers.get("hx-request"):
        return render(
            request,
            "partials/pack_tags.html",
            {
                "pack": library_db.get_pack(conn, pack_id),
                "user": session,
                "tag_error": error,
                **_tag_context(conn, pack_id, session),
            },
        )
    # Without htmx the refusal has to survive a redirect, or a browser
    # with no JavaScript silently drops a name the person typed - the
    # pack page says the `error` its redirect left (webui/notices.py).
    if error:
        return notices.redirect(request, f"/packs/{pack_id}", error=error)
    return RedirectResponse(f"/packs/{pack_id}", status_code=303)


@router.post("/packs/{pack_id}/tags")
def add_pack_tag(
    pack_id: int,
    request: Request,
    name: str = Form(""),
    # Viewer-level, deliberately: the household's expert on a subject is
    # often not the admin, and a tag nobody knowledgeable can type is a
    # tag the library never gets. Inventing a NEW name is part of that
    # rather than an exception to it.
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    _pack_for(conn, pack_id, session)
    # Several at once, a comma between them (library_db.split_typed_tags);
    # the ones that are fine are kept and the line names the ones that
    # were not. An empty box still says what it always did.
    pieces = library_db.split_typed_tags(name, library_db.tag_names(conn)) or [name]
    errors = []
    for piece in pieces:
        try:
            library_db.add_tag_to_packs(conn, [pack_id], piece, user_id=session["user_id"])
        except library_db.TagRefused as refusal:
            errors.append(f"{piece}: {refusal}" if len(pieces) > 1 else str(refusal))
    return _tag_block(request, conn, pack_id, session, "; ".join(errors))


@router.post("/packs/{pack_id}/tags/{tag_id}/hide")
def hide_pack_tag(
    pack_id: int,
    tag_id: int,
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """A viewer's "remove", and the only thing removal does for a viewer:
    it hides the tag from THEM, leaving the shared row alone - even for a
    tag they added themselves. One rule instead of three, and no family
    argument can be settled by deleting somebody else's work."""
    _pack_for(conn, pack_id, session)
    library_db.hide_tag_for_user(conn, session["user_id"], [pack_id], tag_id)
    return _tag_block(request, conn, pack_id, session)


@router.post("/packs/{pack_id}/tags/{tag_id}/unhide")
def unhide_pack_tag(
    pack_id: int,
    tag_id: int,
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    _pack_for(conn, pack_id, session)
    library_db.unhide_tag_for_user(conn, session["user_id"], tag_id, [pack_id])
    return _tag_block(request, conn, pack_id, session)


@router.post("/packs/{pack_id}/tags/{tag_id}/remove")
def remove_pack_tag(
    pack_id: int,
    tag_id: int,
    request: Request,
    # The one tag control on this page that is admin-only, because it is
    # the one that really removes. Deleting a tag from EVERY pack is not
    # here at all - that is tag management, on the Tags page.
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    _pack_for(conn, pack_id, session)
    library_db.remove_tag_from_packs(conn, [pack_id], tag_id)
    return _tag_block(request, conn, pack_id, session)


@router.get("/thumbnails/{model_id}")
def get_thumbnail(
    model_id: int,
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    # The validator is looked up BEFORE the bytes. A pack list is 24 of
    # these, and on a revalidated load none of them should reach the BLOB
    # column at all.
    generated_at = library_db.get_thumbnail_generated_at(conn, model_id, include_hidden=sees_hidden(session))
    if generated_at is None:
        # No Cache-Control on this path, deliberately. A model with no
        # thumbnail yet is ordinary - a backfill fills it in later - and
        # a 404 held for a week would hide that backfill's result.
        raise HTTPException(status_code=404, detail="No thumbnail for this model")

    etag = f'"{generated_at}"'
    if client_already_has(request, etag):
        return not_modified(etag)

    data = library_db.get_thumbnail_data(conn, model_id)
    if data is None:
        raise HTTPException(status_code=404, detail="No thumbnail for this model")
    # WebP, but SNIFFED rather than asserted: the conversion of
    # already-stored PNGs runs in resumable chunks, so a half-converted
    # table is a real state, and one place that reads the format off the
    # bytes cannot drift from what is in the column.
    return Response(
        content=data, media_type=encode.image_media_type(data), headers=cache_headers(etag)
    )


@router.get("/packs/{pack_id}/cover")
def get_pack_cover(
    pack_id: int,
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The pack's own image, downsampled. Same shape as get_thumbnail
    above, and mutable for the same reason that endpoint is: a cover can
    be re-detected by reconcile or replaced by an admin behind an
    unchanged URL, so the answer is a validator and a freshness window,
    never `immutable`."""
    generated_at = library_db.get_pack_cover_generated_at(conn, pack_id, include_hidden=sees_hidden(session))
    if generated_at is None:
        # No Cache-Control: a pack with no cover yet is ordinary - the
        # cover backfill fills it in later - and a 404 held for a week
        # would hide that.
        raise HTTPException(status_code=404, detail="No cover for this pack")

    etag = f'"{generated_at}"'
    if client_already_has(request, etag):
        return not_modified(etag)

    data = library_db.get_pack_cover_data(conn, pack_id)
    if data is None:
        raise HTTPException(status_code=404, detail="No cover for this pack")
    # JPEG, unlike /thumbnails/{model_id}'s PNG - a cover is a
    # photograph and compresses 5.5x better as one (execution/covers.py).
    return Response(content=data, media_type="image/jpeg", headers=cache_headers(etag))


@router.get("/packs/{pack_id}/cover/full")
def get_pack_cover_full(
    pack_id: int,
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The cover at its original size, straight off disk.

    `relative_path` comes out of the database and is joined onto a path
    that is also out of the database, so it goes through ensure_within
    before anything opens it - the same rule as delete_pack's rmtree. A
    row that somehow named `../../etc/passwd` must be a 404, not a file.
    """
    pack = library_db.get_visible_pack(conn, pack_id, include_hidden=sees_hidden(session))
    cover = library_db.get_pack_cover(conn, pack_id)
    if pack is None or cover is None:
        raise HTTPException(status_code=404, detail="No cover for this pack")

    pack_root = Path(pack["stl_out_path"])
    try:
        cover_path = ensure_within(
            pack_root / cover["relative_path"], pack_root, action="read", root_label="the pack folder"
        )
        stat_result = cover_path.stat()
    except (RuntimeError, OSError):
        raise HTTPException(status_code=404, detail="No cover for this pack") from None

    # One stat, reused for the ETag - see get_full_size_preview below for
    # why FileResponse is handed the result rather than left to repeat it.
    response = FileResponse(cover_path, stat_result=stat_result)
    etag = response.headers["etag"]
    if client_already_has(request, etag):
        return not_modified(etag)
    response.headers["Cache-Control"] = IMAGE_CACHE_CONTROL
    return response


@router.get("/packs/{pack_id}/cover/video")
def get_pack_cover_video(
    pack_id: int,
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The video a video cover was rendered from, straight off disk.

    Same shape as /cover/full above and for the same reasons - the path
    comes out of the database and is joined onto another path out of the
    database, so it goes through ensure_within before anything opens it.

    FileResponse is what makes this work rather than merely serve: it
    answers Range requests, so the browser starts playing while the rest
    is still arriving instead of waiting out a 5 MB download. Nothing
    fetches it until a pointer has rested on a thumbnail for a second,
    and the week-long cache means a second hover costs nothing.
    """
    pack = library_db.get_visible_pack(conn, pack_id, include_hidden=sees_hidden(session))
    cover = library_db.get_pack_cover(conn, pack_id)
    if pack is None or cover is None or not cover["video_path"]:
        raise HTTPException(status_code=404, detail="No cover video for this pack")

    pack_root = Path(pack["stl_out_path"])
    try:
        video_path = ensure_within(
            pack_root / cover["video_path"], pack_root, action="read", root_label="the pack folder"
        )
        stat_result = video_path.stat()
    except (RuntimeError, OSError):
        raise HTTPException(status_code=404, detail="No cover video for this pack") from None

    response = FileResponse(video_path, stat_result=stat_result)
    etag = response.headers["etag"]
    if client_already_has(request, etag):
        return not_modified(etag)
    response.headers["Cache-Control"] = IMAGE_CACHE_CONTROL
    return response


@router.get("/packs/{pack_id}/preview/{model_id}")
def get_full_size_preview(
    pack_id: int,
    model_id: int,
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    pack = library_db.get_visible_pack(conn, pack_id, include_hidden=sees_hidden(session))
    model = library_db.get_model(conn, model_id)
    if pack is None or model is None or model["pack_id"] != pack_id:
        raise HTTPException(status_code=404, detail="No such preview")

    pack_root = Path(pack["stl_out_path"])
    # Previews are written as JPEG now, and the PNGs written before that
    # stay exactly where they are - the 5 GB on one library is not worth
    # a conversion pass, and this share is read from far more often than
    # it is written to. So both suffixes are tried, newest first, and at
    # most one extra stat is paid by a model whose preview predates the
    # change.
    preview_path = stat_result = media_type = None
    for preview in previews_folder.previews_of(model["relative_path"], model["preview_by_name"]):
        try:
            # Through ensure_within like every sibling route (cover, cover
            # video, download, mesh, upright): an `_img_/<stem>.jpg` an
            # archive carried in as a link - or an `_img_` folder that is
            # one - would otherwise hand any viewer whatever it points at.
            # A candidate that escapes is treated as absent, so the next
            # suffix still gets its turn.
            candidate = ensure_within(pack_root / preview, pack_root, action="read", root_label="the pack folder")
            # One stat, not two. The is_file() check that used to be here
            # was a stat, and FileResponse stats again on its way out -
            # both over NFS. Handing it the result we already have
            # collapses that, and is also what makes its ETag readable
            # below.
            stat_result = candidate.stat()
        except (RuntimeError, OSError):
            continue
        # The type is the name's, not the resolved path's: a link inside
        # the pack may end in anything.
        preview_path, media_type = candidate, _PREVIEW_MEDIA_TYPES[PurePosixPath(preview).suffix]
        break
    if preview_path is None or stat_result is None:
        raise HTTPException(status_code=404, detail="No full-size preview for this model")

    # Starlette computes an ETag from the file's mtime and size, but only
    # StaticFiles ever acts on If-None-Match - FileResponse just sends
    # the header and always returns the body. Reusing its value rather
    # than recomputing one keeps the two in step.
    response = FileResponse(preview_path, media_type=media_type, stat_result=stat_result)
    etag = response.headers["etag"]
    if client_already_has(request, etag):
        return not_modified(etag)
    response.headers["Cache-Control"] = IMAGE_CACHE_CONTROL
    return response


@router.get("/packs/{pack_id}/download/{model_id}")
def download_model(
    pack_id: int,
    model_id: int,
    request: Request,
    upright: bool = False,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
    config: Config = Depends(get_config),
):
    """The file itself. `?upright=1` serves it with the model's saved
    orientation baked in: the vertices are turned and re-exported as a
    **binary STL copy**, never the file on disk (stl_out is read by other
    software - the DB-only correction already fixes every preview, and
    rewriting the vendor's file is a standing no). A model with no
    correction, or a format that is not mesh-convertible, downloads plain
    even with `?upright=1`. A model found corrupted is given no upright
    copy: the converter reads a damaged file's sound part, so the copy
    would be a repaired file the tool made, under the model's name - its
    plain Download is the file as it is."""
    pack = library_db.get_visible_pack(conn, pack_id, include_hidden=sees_hidden(session))
    model = library_db.get_model(conn, model_id)
    if pack is None or model is None or model["pack_id"] != pack_id:
        raise HTTPException(status_code=404, detail="No such model")
    if (away := out_of_reach(request, conn, pack)) is not None:
        return away

    root = Path(pack["stl_out_path"])
    try:
        # ensure_within, like get_model_mesh and _download_upright: a model
        # file can be a symlink a downloaded archive carried in, and a bare
        # is_file() follows it out of the pack while ensure_within resolves
        # both sides and refuses that.
        abs_path = ensure_within(
            root / model["relative_path"], root, action="read", root_label="the pack folder"
        )
    except RuntimeError:
        raise HTTPException(status_code=404, detail="File missing on disk") from None
    _readable_file(abs_path)

    code = orientation.canonical_or_none(model["orientation"])
    if upright and code is not None and library_db.is_corrupted(conn, model_id):
        raise HTTPException(status_code=422, detail=CORRUPTED_UPRIGHT)
    if upright and code is not None and mesh_export.can_convert(model["ext"]):
        # The render limit guards the conversion; the Settings page's
        # saved share applies to it as to the backfill (omnichest3d/settings.py).
        return _download_upright(request, settings.apply(config, conn), pack, model, abs_path, code)

    return FileResponse(abs_path, filename=Path(model["relative_path"]).name)


def out_of_reach(request: Request, conn: sqlite3.Connection, pack: sqlite3.Row) -> RedirectResponse | None:
    """Back to the pack page with the sentence, when the pack's library is
    set aside or not there, or its own folder is gone - asked of the share
    now - rather than a 404 for a file that is only out of reach. A viewer
    gets this far only before a reading has found the folder gone: marked,
    the pack is not shown to one at all."""
    refusal = library_folders.away_refusal(
        conn, library_folders.folder_of(conn, pack), "its files cannot be downloaded"
    )
    if refusal is None:
        try:
            os.lstat(pack["stl_out_path"])
            return None
        except OSError as exc:
            if not access_problems.is_absent(exc):
                return None
            refusal = "This pack's folder is missing from the share, so its files cannot be downloaded."
    return notices.redirect(request, f"/packs/{pack['id']}", error=refusal)


def _readable_file(path: Path) -> os.stat_result:
    """The file's stat, once it is known to be a file the server can
    open - checked BEFORE a response starts, because a FileResponse that
    cannot open its file fails part-way, as a traceback and a dead
    connection instead of an answer. What counts as a problem, and its
    status, is file_checks.readable_file's; it used to be a 404 "missing
    on disk" for a file that was right there.
    """
    st, problem = file_checks.readable_file(path)
    if problem is not None:
        raise HTTPException(status_code=problem.status, detail=problem.message)
    return st


#: What a busy converter tells the browser to wait before asking again.
_CONVERTER_RETRY_SECONDS = 30


def _converter_busy(e: Exception) -> HTTPException:
    """503 with Retry-After, for a conversion that could not start in
    time. The detail is shown as it is by viewer.js."""
    return HTTPException(status_code=503, detail=str(e), headers={"Retry-After": str(_CONVERTER_RETRY_SECONDS)})


def _unreadable(ext: str, exc: Exception, *paths: Path) -> HTTPException:
    """The 422 for a file its reader could not read, from either mesh
    route: a plain sentence and the reason, with no class name and no
    folder on the server (viewer.unreadable_message); the whole text goes
    to the log."""
    text = " ".join(f"{type(exc).__name__}: {exc}".split())
    logger.warning("the 3D view could not read %s: %s", paths[0], text)
    return HTTPException(
        status_code=422, detail=unreadable_message(ext, text, tuple(str(path) for path in paths))
    )


def _refuse_over_the_render_limit(config: Config, model, stat_result: os.stat_result, *, kind: str = "full") -> None:
    """The 413 for a model whose conversion needs more memory than one may
    use now (Config.model_limit), for either mesh route. Not for one whose
    converted mesh is kept: sending a file needs none of it, and such a
    model was refused whenever the memory was short. It says what the
    conversion needs, and that the refusal is for now: the memory free is
    measured at each request."""
    if mesh_cache.is_kept(config.config_path, model["id"], stat_result, kind):
        return
    cost = render_cost_bytes(model["ext"], stat_result.st_size)
    limit = config.model_limit()
    if limit and cost > limit:
        raise HTTPException(
            status_code=413,
            detail=(
                f"Converting this {format_gb(stat_result.st_size)} model needs about "
                f"{format_gb(int(cost * RENDER_PEAK_RSS_RATIO))} of memory on the server, more than a conversion "
                "may use now. Try again when more memory is free."
            ),
        )


#: How long before its conversion's time limit a CAD file's reading ends, so
#: that what comes back is the reader's answer and not a stopped worker.
_CAD_MARGIN_SECONDS = 20.0


def _cad_limits(config: Config, model, timeout: float) -> cad_mesh.Limits | None:
    """What reading a STEP or IGES file may take for either mesh route, or
    None for another format: the memory of one render, and every core, since
    somebody is waiting."""
    if model["ext"] not in cad_mesh.CAD_EXTS:
        return None
    memory = int(config.model_limit() * RENDER_PEAK_RSS_RATIO)
    return cad_mesh.limits_within(memory, timeout - _CAD_MARGIN_SECONDS, all_cores=True)


def _cad_needs_memory(e: cad_mesh.NotEnoughMemory, *, copy: bool = False) -> HTTPException:
    """The 413 for a CAD file whose reading ran out of the memory it may
    take: `copy` is the upright one, made at the full precision alone."""
    what = "Making this copy at the full precision" if copy else "Converting this model"
    if isinstance(e, cad_mesh.OverTheMost):
        most = f"{cad_mesh.MOST_MEMORY_BYTES / 1e9:g} GB"
        return HTTPException(
            status_code=413,
            detail=f"{what} needs more than {most} of memory on the server, the most that a STEP or IGES file may use.",
        )
    return HTTPException(
        status_code=413,
        detail=(
            f"{what} needs more memory on the server than a conversion may use now. "
            "Try again when more memory is free."
        ),
    )


def _download_upright(request, config, pack, model, abs_path: Path, code: str) -> FileResponse:
    """Stream `model` with orientation `code` baked into a binary-STL copy.

    Mirrors get_model_mesh's conversion path: the same render ceiling
    guards the worker's memory, the same mesh cache keeps the bake (keyed
    by an "up<code>" flavour so it never collides with the viewer's
    orientation-agnostic mesh), and the same worker does the load so a
    file too big for RAM takes the worker, not the server. The download's
    name gets an "-upright.stl" suffix: it labels the correction and, for
    a 3MF/OBJ/FBX turned into STL, makes the changed type plain rather
    than silently handing back a different format under the old name."""
    root = Path(pack["stl_out_path"])
    try:
        resolved = ensure_within(
            root / model["relative_path"], root, action="read", root_label="the pack folder"
        )
    except (RuntimeError, OSError):
        raise HTTPException(status_code=404, detail="File missing on disk") from None
    stat_result = _readable_file(resolved)

    etag = mesh_export.upright_etag(stat_result.st_mtime_ns, stat_result.st_size, code)
    if client_already_has(request, etag):
        return not_modified(etag)

    _refuse_over_the_render_limit(config, model, stat_result, kind=mesh_export.upright_kind(code))

    converter = request.app.state.mesh_converter
    timeout = mesh_export.conversion_timeout_seconds(int(stat_result.st_size * mesh_size_weight(model["ext"])))

    limits = _cad_limits(config, model, timeout)

    def _build(destination: Path) -> int:
        return converter.convert_upright(resolved, model["ext"], code, destination, timeout=timeout, limits=limits)

    try:
        cached = mesh_cache.get_or_build(
            config.config_path,
            model["id"],
            stat_result,
            config.viewer_cache_bytes,
            _build,
            kind=mesh_export.upright_kind(code),
            slot=converter.slot,
        )
    except mesh_export.ConverterBusy as e:
        raise _converter_busy(e) from None
    except mesh_export.MeshConversionKilled as e:
        raise HTTPException(status_code=503, detail=str(e)) from None
    except cad_mesh.NotEnoughMemory as e:
        raise _cad_needs_memory(e, copy=True) from None
    except Exception as e:  # noqa: BLE001 - any loader failure is a 422 naming the reason
        raise _unreadable(model["ext"], e, resolved, root / model["relative_path"]) from None

    filename = f"{Path(model['relative_path']).stem}-upright.stl"
    response = mesh_cache.MeshResponse(cached, media_type="model/stl", filename=filename)
    response.headers["ETag"] = etag
    return response


@router.get("/packs/{pack_id}/models/{model_id}/view")
def view_model(
    pack_id: int,
    model_id: int,
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
    config: Config = Depends(get_config),
):
    """The full-window 3D viewer for one model.

    Passes `user` explicitly, like every full page here - without it
    base.html draws no nav at all - and leans on `_render` for the CSRF
    token the nav's logout form needs.
    """
    model = _model_in_pack(conn, pack_id, model_id, session)
    pack = _pack_for(conn, pack_id, session)
    # Its menu offers no slicer for a corrupted file, and its page no 3D
    # view.
    corrupted = library_db.is_corrupted(conn, model_id)
    return render(
        request,
        "model_view.html",
        {
            "pack": pack,
            "model": model,
            "user": session,
            "state": _viewer_state(
                model, config, corrupted=corrupted, unpacked=_unpacked_bytes(pack, model, config, corrupted)
            ),
            "mesh_url": f"/packs/{pack_id}/models/{model_id}/mesh.stl",
            "download_url": f"/packs/{pack_id}/download/{model_id}",
            # One model, so there is no row to swap and no element budget
            # to keep: the slicers are simply listed (architecture.md,
            # "The helper relay").
            "offer": routes_open.open_offer(request, conn, session, pack),
            "corrupted": corrupted,
            # The colours its print uses and what the Filament Manager has
            # for them: the pack page's pop-up, on the page.
            **_colour_matches_context(request, conn, session, pack_id, model),
        },
    )


def _unpacked_bytes(pack, model, config: Config, corrupted: bool) -> int | None:
    """The unpacked size the 3D view's limit goes by, read from the file only
    for a model it decides (viewer.judged_unpacked). None for any other, and
    for a file that is missing or leads out of its pack's folder, which the
    mesh route answers for."""
    if corrupted or not judged_unpacked(model, config):
        return None
    root = Path(pack["stl_out_path"])
    try:
        path = ensure_within(root / model["relative_path"], root, action="read", root_label="the pack folder")
    except (RuntimeError, OSError):
        return None
    return mesh_export.unpacked_bytes(path)


def _colour_matches_context(
    request: Request, conn: sqlite3.Connection, session, pack_id: int, model, asked=None, *, refused: str = ""
) -> dict:
    """What the colours pop-up draws for one model, and the model's page
    under its 3D view (webui/colour_matches.py), with what its boxes
    sent: the address's, or a template button's form (`asked`).

    Spoolman is read as the Filaments page reads it, through the
    heartbeat's copy: fresh when the pop-up opens, and the copy while its
    boxes are changed, so a pick is made among what was shown. The copy,
    with when it was read, when Spoolman does not answer; the colours
    alone when there is no copy, or no Spoolman.

    `use` sets the boxes as a template has them, or as the file has its
    colours (`file`, the first recommendations); `ask` draws a template's
    row asking whether to delete it (show before delete)."""
    asked = dict(request.query_params.items() if asked is None else asked)
    colours = library_db.colours_of_models(conn, [model["id"]]).get(model["id"], [])
    templates = library_db.colour_templates(conn, model["id"]) if colours else []
    materials = colour_matches.Materials(settings.saved_or_default(conn, settings.MATERIALS_ALIKE))
    use = asked.pop("use", "")
    if use:
        chosen = next((picks for template, picks in templates if str(template["id"]) == use), None)
        if use == "file" or chosen is not None:
            asked = {key: value for key, value in asked.items() if not key.startswith(("pick_", "material_", "was_"))}
            if chosen is not None:
                asked |= colour_matches.template_asked(chosen, colours, materials)
    try:
        asking = int(asked.pop("ask", "") or 0)
    except ValueError:
        asking = 0
    watch = request.app.state.spoolman_watch
    address = watch.address
    said, problem, kept = "", "", None
    if address and colours:
        if asked.get("read") and watch.kept(address) is not None:
            kept, fresh, failure = watch.kept(address), watch.answering(address), None
        else:
            reading = watch.read(address, spoolman.read_inventory)
            kept, fresh, failure = reading.kept, reading.fresh, reading.problem
        stopped = watch.stopped_at(address)
        if stopped is not None:
            said = "down"
        elif not fresh:
            said, problem = "problem", routes_filaments.problem_said(failure)
    else:
        stopped = None
    inventory = kept.value if kept is not None else None
    same = settings.saved_or_default(conn, settings.COLOUR_SAME)
    close = settings.saved_or_default(conn, settings.COLOUR_CLOSE)
    matches = colour_matches.build(
        colours,
        inventory,
        same=same,
        close=close,
        materials=materials,
        asked=asked,
        ghosts=colour_matches.ghosts_of(templates, inventory, materials) if inventory is not None else None,
    )
    read = kept.read_at.isoformat(timespec="seconds") if kept is not None else ""
    state = colour_matches.state_of(matches, read)
    colours_url = f"/packs/{pack_id}/models/{model['id']}/colours"
    return {
        "colours": colours,
        "matches": matches,
        # Not `spoolman_address`, which every page has for its menu
        # (webui/templating.py) and which would win.
        "matched_address": address,
        "matched_said": said,
        "matched_problem": problem,
        "matched_stopped": stopped.isoformat(timespec="seconds") if stopped else "",
        "matched_read": read,
        "colours_url": colours_url,
        # The templates, what the pop-up shows as a template's buttons
        # send it, and its links' addresses.
        "templates": colour_matches.templates_shown(
            templates,
            colours,
            inventory,
            same=same,
            close=close,
            materials=materials,
            user_id=session["user_id"],
            admin=session["role"] == "admin",
            hidden_prints=frozenset() if sees_hidden(session) else library_db.prints_hidden_from_viewers(conn),
        ),
        "asking": asking,
        "refused": refused,
        # Not `state`, which the model's page has for its 3D view.
        "matches_state": state,
        "state_url": lambda **more: f"{colours_url}?{urlencode([*state, *more.items()])}",
        "templates_url": f"/packs/{pack_id}/models/{model['id']}/colour-templates",
    }


async def _form_fields(request: Request) -> dict[str, str]:
    """A template button's form, every field of it by name: its state's
    fields are the boxes', which vary with the file (_colour_matches_context).
    The CSRF check has read it already, and Starlette keeps what it read."""
    return {key: value for key, value in (await request.form()).multi_items() if isinstance(value, str)}


def _colours_answer(request: Request, conn: sqlite3.Connection, session, pack_id: int, model, fields, refused=""):
    """What a template button answers: the pop-up drawn again as it was,
    or, without JavaScript, the model's page with the same boxes."""
    asked = {key: value for key, value in fields.items() if key not in ("csrf_token", "name", "printed")}
    if not request.headers.get("hx-request"):
        query = urlencode(list(asked.items()))
        return RedirectResponse(
            f"/packs/{pack_id}/models/{model['id']}/view" + (f"?{query}" if query else "") + "#colours",
            status_code=303,
        )
    return render(
        request,
        "partials/colour_matches.html",
        {"pack": _pack_for(conn, pack_id, session), "model": model, "user": session}
        | _colour_matches_context(request, conn, session, pack_id, model, asked, refused=refused),
    )


def _template_of(conn: sqlite3.Connection, model_id: int, template_id: int) -> sqlite3.Row:
    template = library_db.colour_template(conn, template_id)
    if template is None or template["model_id"] != model_id:
        raise HTTPException(status_code=404, detail="No such color template")
    return template


@router.get("/packs/{pack_id}/models/{model_id}/colour-templates")
def drawn_colour_templates(
    pack_id: int,
    model_id: int,
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The model's color templates for its 3D view's Colors box, asked
    for as the view opens, so that one saved since the page was drawn is
    there. Its filaments are the heartbeat's copy's, else the templates'
    own copies: opening a 3D view reads no Spoolman."""
    model = _model_in_pack(conn, pack_id, model_id, session)
    drawn = colour_matches.templates_drawn(
        library_db.colour_templates(conn, model["id"]), *_kept_filaments(request, conn)
    )
    return JSONResponse({"templates": drawn}, headers={"Cache-Control": "no-store"})


def _kept_filaments(request: Request, conn: sqlite3.Connection):
    """The heartbeat's copy of Spoolman, or None, and the materials that
    count as the same: what the 3D view's color templates are drawn and
    saved with, without a read."""
    watch = request.app.state.spoolman_watch
    kept = watch.kept(watch.address) if watch.address else None
    materials = colour_matches.Materials(settings.saved_or_default(conn, settings.MATERIALS_ALIKE))
    return (kept.value if kept is not None else None), materials


@router.post("/packs/{pack_id}/models/{model_id}/colour-templates/view")
def save_viewed_colours(
    pack_id: int,
    model_id: int,
    request: Request,
    fields: dict = Depends(_form_fields),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Save as template in the 3D view: the colors it shows, picked or not
    (colour_matches.picks_on_view), and the name typed, if any. Any account
    may, viewers included. Answers with the new template's id and all the
    model's templates, for the Colors box."""
    model = _model_in_pack(conn, pack_id, model_id, session)
    inventory, materials = _kept_filaments(request, conn)
    colours = library_db.colours_of_models(conn, [model["id"]]).get(model["id"], [])
    templates = library_db.colour_templates(conn, model["id"])
    try:
        picks = colour_matches.picks_on_view(colours, fields, templates, inventory, materials)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if not any(pick.colours for pick in picks):
        raise HTTPException(status_code=400, detail="Pick a color first.")
    template_id = library_db.add_colour_template(
        conn, model["id"], str(fields.get("name", ""))[:200], picks, user_id=session["user_id"]
    )
    drawn = colour_matches.templates_drawn(library_db.colour_templates(conn, model["id"]), inventory, materials)
    return JSONResponse({"id": template_id, "templates": drawn}, headers={"Cache-Control": "no-store"})


@router.post("/packs/{pack_id}/models/{model_id}/colour-templates")
def add_colour_template(
    pack_id: int,
    model_id: int,
    request: Request,
    fields: dict = Depends(_form_fields),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Save as template: the picks the pop-up shows, each with a copy of
    its filament, and the name typed, if any. Any account may. Refused,
    in the pop-up, with no pick at all."""
    model = _model_in_pack(conn, pack_id, model_id, session)
    asked = {key: value for key, value in fields.items() if key not in ("csrf_token", "name")}
    shown = _colour_matches_context(request, conn, session, pack_id, model, asked)
    picks = colour_matches.picks_of(shown["matches"])
    if not shown["matches"].matched or not any(pick.filament_id is not None for pick in picks):
        return _colours_answer(
            request, conn, session, pack_id, model, fields, refused="Pick a filament for a color first."
        )
    library_db.add_colour_template(
        conn, model_id, str(fields.get("name", ""))[:200], picks, user_id=session["user_id"]
    )
    return _colours_answer(request, conn, session, pack_id, model, fields)


@router.post("/packs/{pack_id}/models/{model_id}/colour-templates/{template_id}/printed")
def colour_template_printed(
    pack_id: int,
    model_id: int,
    template_id: int,
    request: Request,
    fields: dict = Depends(_form_fields),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Printed on a template, ticked or not, by any account: ticked, the
    file is marked printed too. The checkbox posts "off" from a hidden
    field unless it is ticked, as a Settings switch does."""
    model = _model_in_pack(conn, pack_id, model_id, session)
    _template_of(conn, model_id, template_id)
    library_db.set_colour_template_printed(conn, template_id, fields.get("printed") == "on")
    return _colours_answer(request, conn, session, pack_id, model, fields)


@router.post("/packs/{pack_id}/models/{model_id}/colour-templates/{template_id}/delete")
def delete_colour_template(
    pack_id: int,
    model_id: int,
    template_id: int,
    request: Request,
    fields: dict = Depends(_form_fields),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """A template deleted, by its maker or an admin, once its row has
    asked (Delete…, then Delete)."""
    model = _model_in_pack(conn, pack_id, model_id, session)
    template = _template_of(conn, model_id, template_id)
    if session["role"] != "admin" and template["made_by"] != session["user_id"]:
        raise HTTPException(status_code=403, detail="Only its maker or an admin deletes a color template")
    library_db.delete_colour_template(conn, template_id)
    return _colours_answer(request, conn, session, pack_id, model, fields)


@router.get("/packs/{pack_id}/models/{model_id}/colours")
def model_colours(
    pack_id: int,
    model_id: int,
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The colours pop-up of the pack page's colour column: what a fetch
    opens in the pop-up, and what its boxes ask for again. A plain
    request, a click with JavaScript off, goes to the model's page,
    which shows the same with what the boxes sent."""
    model = _model_in_pack(conn, pack_id, model_id, session)
    if not request.headers.get("hx-request"):
        query = request.url.query
        return RedirectResponse(
            f"/packs/{pack_id}/models/{model_id}/view" + (f"?{query}" if query else "") + "#colours",
            status_code=303,
        )
    return render(
        request,
        "partials/colour_matches.html",
        {"pack": _pack_for(conn, pack_id, session), "model": model, "user": session}
        | _colour_matches_context(request, conn, session, pack_id, model),
    )


def _found_corrupted(conn: sqlite3.Connection, model_id: int, path: Path) -> bool:
    """Whether a binary STL is corrupted, and so given no 3D view: a
    damaged one's scrambled records hold coordinates up to 3.4e38, which
    the browser's parser keeps - it drops only NaN - and its sound part
    alone would make a model marked corrupted look sound.

    The verdict on the file decides (`model_checks`, schema 58). A model
    not judged yet - drawn before the verdicts were kept, or not drawn at
    all - is judged here, once, a chunk of records at a time, and its
    verdict kept for its row's marks and the next view. A file that
    cannot be judged is served as it stands, as before."""
    row = library_db.model_check(conn, model_id)
    if row is not None:
        return row["kind"] is not None
    verdict = integrity.judge_unread_stl(path)
    if verdict is None:
        return False
    with conn:
        library_db.record_check(conn, model_id, verdict)
    return verdict.kind is not None


def _judged_first(
    conn: sqlite3.Connection, converter: mesh_export.MeshConverter, model: sqlite3.Row, path: Path, timeout: float
) -> bool:
    """Whether a model the converter would draw is corrupted, judged on its first view. A cut-short
    or start-overwritten binary STL, and a damaged text STL, OBJ or 3MF, would be converted to its
    sound part and shown with no verdict and no word. So a model with no verdict, of a format the
    rule knows - a Blender file too - is read once in the converter's worker as the check job reads
    it, its verdict kept for its row's marks and the next view, and refused when it names a kind. A
    file that cannot be judged is converted. The worker's own failures answer as a conversion's do."""
    if model["ext"] not in mesh_export.JUDGED_EXTS or library_db.model_check(conn, model["id"]) is not None:
        return False
    try:
        verdict = converter.judge(path, model["ext"], timeout=timeout)
    except mesh_export.ConverterBusy as e:
        raise _converter_busy(e) from None
    except mesh_export.MeshConversionKilled as e:
        raise HTTPException(status_code=503, detail=str(e)) from None
    if verdict is None:
        return False
    with conn:
        library_db.record_check(conn, model["id"], verdict)
    return verdict.kind is not None


@router.get("/packs/{pack_id}/models/{model_id}/mesh.stl")
def get_model_mesh(
    pack_id: int,
    model_id: int,
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
    config: Config = Depends(get_config),
):
    """The model as binary STL, for viewer.js to parse. A binary STL is streamed as
    it stands, with Range and its own ETag; anything else - an ASCII STL, or a 3MF,
    OBJ, FBX or Blender file - is converted once in a worker process, kept in the
    mesh cache, and served from there, so the browser's progress bar has a
    Content-Length and the parser has one format to know. A model found corrupted
    is refused, whatever page asked, and so is one found so on its first view: a
    binary STL of exactly its count here (_found_corrupted), and any other STL,
    OBJ, 3MF or Blender file in the converter's worker, before it is converted
    (_judged_first).
    """
    model = _model_in_pack(conn, pack_id, model_id, session)
    pack = _pack_for(conn, pack_id, session)
    # The render limit guards the conversion below; the Settings page's
    # saved share applies to it as to the backfill (omnichest3d/settings.py).
    config = settings.apply(config, conn)

    corrupted = library_db.is_corrupted(conn, model_id)
    state = _viewer_state(
        model, config, corrupted=corrupted, unpacked=_unpacked_bytes(pack, model, config, corrupted)
    )
    if state.status == "unsupported":
        raise HTTPException(status_code=415, detail=state.message)
    if state.status == "corrupted":
        raise HTTPException(status_code=422, detail=state.message)
    if state.status == "too_large":
        raise HTTPException(status_code=413, detail=state.message)

    root = Path(pack["stl_out_path"])
    try:
        # ensure_within, like download_model and _download_upright beside
        # it: the file can be a symlink a downloaded archive carried in,
        # and resolving both sides is what stops one reaching outside the
        # pack folder.
        abs_path = ensure_within(
            root / model["relative_path"], root, action="read", root_label="the pack folder"
        )
    except (RuntimeError, OSError):
        raise HTTPException(status_code=404, detail="File missing on disk") from None
    stat_result = _readable_file(abs_path)

    if model["ext"] == "stl" and mesh_export.is_binary_stl(abs_path, stat_result.st_size):
        if _found_corrupted(conn, model_id, abs_path):
            raise HTTPException(status_code=422, detail=CORRUPTED_VIEW)
        # Asked about at every open, so the file's own validator answers
        # it: Starlette's FileResponse sends an ETag but answers
        # If-None-Match with the whole file.
        etag = f'"{stat_result.st_mtime_ns}-{stat_result.st_size}"'
        if client_already_has(request, etag):
            return not_modified(etag, MESH_CACHE_CONTROL)
        response = FileResponse(abs_path, media_type="model/stl", stat_result=stat_result)
        response.headers["ETag"] = etag
        response.headers["Cache-Control"] = MESH_CACHE_CONTROL
        return response

    converter = request.app.state.mesh_converter
    # By the mesh it holds, as the upright download's (mesh_export's
    # CONVERT_BASE_SECONDS): the memory weight, which this used, is not time.
    timeout = mesh_export.conversion_timeout_seconds(int(stat_result.st_size * mesh_size_weight(model["ext"])))
    if _judged_first(conn, converter, model, abs_path, timeout):
        raise HTTPException(status_code=422, detail=CORRUPTED_VIEW)

    etag = mesh_export.export_etag(stat_result.st_mtime_ns, stat_result.st_size)
    if client_already_has(request, etag):
        return not_modified(etag, MESH_CACHE_CONTROL)

    # The render ceiling protects the conversion WORKER's memory, where
    # the viewer ceiling above protects the reader's tab. A file can
    # convert to a mesh a browser holds easily yet cost the loader far
    # more to build - an OBJ about 8 times its size in memory, a Blender
    # file about 140 times - so this
    # estimates the loader's cost the way the thumbnail backfill does
    # (config.render_cost_bytes) and refuses before the worker is asked.
    _refuse_over_the_render_limit(config, model, stat_result)

    limits = _cad_limits(config, model, timeout)

    def _build(destination: Path) -> int:
        return converter.convert(abs_path, model["ext"], destination, timeout=timeout, limits=limits)

    try:
        cached = mesh_cache.get_or_build(
            config.config_path, model_id, stat_result, config.viewer_cache_bytes, _build, slot=converter.slot
        )
    except mesh_export.ConverterBusy as e:
        raise _converter_busy(e) from None
    except mesh_export.MeshConversionKilled as e:
        raise HTTPException(status_code=503, detail=str(e)) from None
    except cad_mesh.NotEnoughMemory as e:
        raise _cad_needs_memory(e) from None
    except Exception as e:  # noqa: BLE001 - any loader failure is a 422 naming the reason
        raise _unreadable(model["ext"], e, abs_path, root / model["relative_path"]) from None

    # The viewer estimate decided what the row offered; the real converted
    # size decides what is sent. A mesh that turned out larger than the
    # tab limit is refused here, even though its row invited it.
    mesh_stat = cached.stat()
    if config.viewer_max_model_bytes and mesh_stat.st_size > config.viewer_max_model_bytes:
        mesh_cache.discard(cached)
        raise HTTPException(
            status_code=413,
            detail=(
                f"{format_gb(stat_result.st_size)} model converts to "
                f"{format_gb(mesh_stat.st_size)} of mesh, over this installation's "
                f"{format_gb(config.viewer_max_model_bytes)} viewer limit"
            ),
        )

    response = mesh_cache.MeshResponse(cached, media_type="model/stl", stat_result=mesh_stat)
    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = MESH_CACHE_CONTROL
    return response


@router.get("/packs/{pack_id}/download")
def download_pack(
    pack_id: int,
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    pack = library_db.get_visible_pack(conn, pack_id, include_hidden=sees_hidden(session))
    if pack is None:
        raise HTTPException(status_code=404, detail="No such pack")
    if (away := out_of_reach(request, conn, pack)) is not None:
        return away

    pack_dir = Path(pack["stl_out_path"])
    if not pack_dir.is_dir():
        raise HTTPException(status_code=404, detail="Pack folder missing on disk")

    # The `_img_` files the archive carried in are pack content and go
    # into the zip; this tool's own renders do not. The connection is
    # already in hand.
    files = downloads.iter_pack_files(
        pack_dir, pack["display_name"], library_db.pack_original_images(conn, pack_id)
    )
    headers = {"Content-Disposition": downloads.content_disposition(f"{pack['display_name']}.zip")}
    return StreamingResponse(downloads.stream_zip(files), media_type="application/zip", headers=headers)


@router.get("/packs/{pack_id}/download-folder")
def download_folder(
    pack_id: int,
    folder: str,
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    pack = library_db.get_visible_pack(conn, pack_id, include_hidden=sees_hidden(session))
    if pack is None:
        raise HTTPException(status_code=404, detail="No such pack")
    if (away := out_of_reach(request, conn, pack)) is not None:
        return away

    pack_dir = Path(pack["stl_out_path"]).resolve()
    folder_dir = (pack_dir / folder).resolve()
    if folder_dir != pack_dir and pack_dir not in folder_dir.parents:
        raise HTTPException(status_code=404, detail="No such folder")
    if not folder_dir.is_dir():
        raise HTTPException(status_code=404, detail="No such folder")

    root_name = Path(folder).name
    # Re-based on the folder being zipped, since the stored paths are
    # relative to the PACK.
    prefix = folder_dir.relative_to(pack_dir).as_posix()
    stored = library_db.pack_original_images(conn, pack_id)
    if prefix in ("", "."):  # the whole pack, reached through this route
        originals = stored
    else:
        originals = {
            relative[len(prefix) + 1 :] for relative in stored if relative.startswith(f"{prefix}/")
        }
    files = downloads.iter_pack_files(folder_dir, root_name, originals)
    name = f"{pack['display_name']} - {root_name}.zip"
    headers = {"Content-Disposition": downloads.content_disposition(name)}
    return StreamingResponse(downloads.stream_zip(files), media_type="application/zip", headers=headers)


@router.get("/packs/{pack_id}/download-selected")
def download_selected(
    pack_id: int,
    request: Request,
    ids: list[int] = Query(default=[]),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The models ticked on the pack page, as one ZIP. The download route
    for somebody without the helper, beside the pack's and each folder's.

    Each file keeps its place in the pack, under a folder named after it,
    exactly as it would sit in the pack's own ZIP - so two `Base.stl` from
    two folders cannot collide, and unzipping a selection and the whole
    pack into one place gives the same tree. Files as stored: an upright
    copy is the single-model Download's job.

    A ticked id that is not a model of this pack (any more), or whose file
    has gone or leads out of the pack, is left out rather than refused -
    the count in the file name is what was really zipped. Refusals go
    back to the pack page as a sentence, like Delete's."""
    pack = _pack_for(conn, pack_id, session)

    def refuse(message: str) -> RedirectResponse:
        return notices.redirect(request, f"/packs/{pack_id}", error=message)

    if not ids:
        return refuse("Select the models to download first.")
    if (away := out_of_reach(request, conn, pack)) is not None:
        return away
    selected = model_selection.read(conn, pack_id, ids)
    if selected.over(model_selection.MAX_ZIP):
        return refuse(
            f"A ZIP of selected models holds up to {model_selection.MAX_ZIP}, and {selected.requested} "
            "are selected. Deselect some, or download the pack or a folder instead."
        )
    if not selected.models:
        return refuse("None of the selected models is in this pack anymore.")

    pack_dir = Path(pack["stl_out_path"])
    files: list[tuple[Path, str]] = []
    for model in selected.models:
        try:
            # ensure_within, as download_model does: a model file can be a
            # symlink an archive carried in, pointing out of the pack.
            abs_path = ensure_within(
                pack_dir / model["relative_path"], pack_dir, action="read", root_label="the pack folder"
            )
        except RuntimeError, OSError:
            continue
        # Opened here, not only by the zip: a file the server cannot read
        # is logged with its reason and left out BEFORE the name says how
        # many went in (architecture.md, "Library permissions").
        _, problem = file_checks.readable_file(abs_path)
        if problem is None:
            files.append((abs_path, f"{pack['display_name']}/{model['relative_path']}"))
    if not files:
        return refuse("None of the selected models' files can be read on the server.")

    name = f"{pack['display_name']} - {len(files)} selected.zip"
    headers = {"Content-Disposition": downloads.content_disposition(name)}
    return StreamingResponse(downloads.stream_zip(files), media_type="application/zip", headers=headers)


#: Appended to wherever a dock action sends the reader afterwards. The
#: browser holds the selection (see base.html), so only the browser can
#: drop it - and only once the server confirms the action happened. A
#: merge confirmation the reader backs out of must NOT lose the ticks
#: that got them there, which is why this is not sent on submit.
SELECTION_CONSUMED = "selection=clear"


def selection_consumed(url: str) -> str:
    return f"{url}{'&' if '?' in url else '?'}{SELECTION_CONSUMED}"


@router.post("/packs/bulk/favorite")
def bulk_favorite(
    ids: list[int] = Form(default=[]),
    mark: str = Form("on"),
    back: str = Form("/packs"),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Viewer-level, like every other mark: a favorite is personal, and
    nothing here can damage the library (architecture.md, "Print
    technology, printed status, marks").

    No confirmation page, deliberately, though the dock's other actions
    have one. The rule those follow is about damage that is expensive to
    undo; this is one click to reverse and the button to do it sits
    beside the one that did it. A confirmation here would be a dialog
    that teaches people to dismiss dialogs.
    """
    # Only the packs this account may see. A mark on a hidden pack would
    # reveal nothing, but the dock's Tag... form beside it would reveal
    # the name, so the three forms now share the one rule.
    ids = [row["id"] for row in library_db.selected_pack_rows(conn, ids, include_hidden=sees_hidden(session))]
    library_db.set_pack_marks(conn, session["user_id"], "favorite", ids, marked=(mark == "on"))
    return RedirectResponse(selection_consumed(safe_back(back)), status_code=303)


@router.post("/marks/{kind}/{entity_type}/{entity_id}")
def toggle_mark(
    kind: str,
    entity_type: str,
    entity_id: int,
    request: Request,
    # Sent by a compact button (the pack list's rows), so the one that
    # comes back is compact too - _macros.html, mark_button.
    compact: bool = Form(False),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    if kind not in ("favorite", "wishlist") or entity_type not in ("pack", "model"):
        raise HTTPException(status_code=404, detail="No such mark")

    # A mark on a pack a viewer cannot see would put its name on the
    # shared wishlist, which is a way to learn a hidden pack exists
    # without ever being shown it.
    if entity_type == "pack":
        if library_db.get_visible_pack(conn, entity_id, include_hidden=sees_hidden(session)) is None:
            raise HTTPException(status_code=404, detail="No such pack")
        now_marked = library_db.toggle_mark(conn, session["user_id"], kind, pack_id=entity_id)
    else:
        if library_db.get_visible_pack_for_model(
            conn, entity_id, include_hidden=sees_hidden(session)
        ) is None:
            raise HTTPException(status_code=404, detail="No such model")
        now_marked = library_db.toggle_mark(conn, session["user_id"], kind, model_id=entity_id)

    if request.headers.get("hx-request"):
        return render(
            request,
            "partials/mark_button.html",
            {
                "kind": kind,
                "entity_type": entity_type,
                "entity_id": entity_id,
                "marked": now_marked,
                "compact": compact,
            },
        )
    return RedirectResponse(request.headers.get("referer") or "/packs", status_code=303)


@router.post("/packs/{pack_id}/models/{model_id}/printed-status")
def set_printed_status(
    pack_id: int,
    model_id: int,
    request: Request,
    status: str = Form(...),
    # The pack search and folder this row was found under, carried by the
    # form so a no-JS save puts the reader back where they were. Without
    # it, marking one of six matching files printed inside a 2,049-model
    # pack drops you back into all 2,049 - which is the scrolling the
    # search box exists to end.
    q: str = Form(""),
    folder: str | None = Form(None),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The printed status alone. The printer has its own endpoint: this
    WebUI's standing rule is that a deliberate edit saves itself and
    touches only its own field. The shortest way to keep that true is
    for the request to carry only the field it is about."""
    _model_in_pack(conn, pack_id, model_id, session)
    if status not in ("successful", "failed", "none"):
        raise HTTPException(status_code=400, detail="Invalid status")
    library_db.set_model_printed_status(conn, model_id, status)
    return _saved(request, conn, pack_id, model_id, q, folder, session, "printed-status")


@router.post("/packs/{pack_id}/models/{model_id}/printer")
def set_model_printer(
    pack_id: int,
    model_id: int,
    request: Request,
    printer_id: str = Form(""),
    q: str = Form(""),
    folder: str | None = Form(None),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The printer alone, leaving the printed status as it was. Empty
    means no printer, which is a real answer - a model can be printed on
    a printer this installation no longer has."""
    _model_in_pack(conn, pack_id, model_id, session)
    library_db.set_model_printer(conn, model_id, _printer_id_value(conn, printer_id))
    return _saved(request, conn, pack_id, model_id, q, folder, session, "printer")


@router.post("/packs/{pack_id}/models/{model_id}/print-technology")
def set_model_print_technology(
    pack_id: int,
    model_id: int,
    request: Request,
    print_technology: str = Form(""),
    q: str = Form(""),
    folder: str | None = Form(None),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """What this model is printed with, said by a user.

    Detection at accept time guesses from folder and file names and is
    deliberately conservative, so the value is often right and sometimes
    absent - which is exactly the case a human correction is for. Empty
    means "unset", which is a real answer and not a refusal to choose.
    """
    _model_in_pack(conn, pack_id, model_id, session)
    if print_technology not in ("resin", "fdm", "both", ""):
        raise HTTPException(status_code=400, detail="Invalid print technology")
    library_db.set_model_print_technology(conn, model_id, print_technology or None)
    return _saved(request, conn, pack_id, model_id, q, folder, session, "print-technology")


#: What a folder mover cannot do to a pack in a library that cannot be
#: written, as the pack page and the dock say it.
_FOLDER_MOVES = "renamed, moved or deleted"


def _browse_only(conn: sqlite3.Connection, pack: sqlite3.Row) -> str | None:
    library = library_folders.folder_of(conn, pack)
    if library is None:
        return None
    return library_folders.refusal(conn, library, _FOLDER_MOVES, ask="if refused").sentence


def _library_options(conn: sqlite3.Connection, session, facets: library_db.PackFacets) -> list[tuple[str, int]]:
    """The Library dropdown's (label, packs) pairs, by label; none, and
    no dropdown, while the session sees only one library. Every library
    is offered, a 0 beside one the other filters leave nothing in: there
    are a handful, and a list that changes as you type cannot be aimed
    at. A viewer is offered only the libraries holding a pack they may
    see - a library whose categories an admin has all hidden is not
    shown to viewers - whatever the filters."""
    libraries = [library for library in library_folders.folders(conn) if library.forgotten_at is None]
    if not sees_hidden(session):
        seen = library_db.libraries_viewers_see(conn)
        libraries = [library for library in libraries if library.id in seen]
    if len(libraries) < 2:
        return []
    return [
        (library.label, facets.libraries.get(library.id, 0))
        for library in sorted(libraries, key=lambda library: library.label.casefold())
    ]


def _folder_gone(pack: sqlite3.Row) -> str | None:
    """Why an admin sees *folder missing* on a pack a reading found gone from
    the share; None on any other."""
    if not pack["missing_since"]:
        return None
    return (
        f"Its folder is missing from the share, first noticed {times_ago.words(pack['missing_since'])}. "
        "Viewers do not see this pack until the folder is found again."
    )


def _away_libraries(conn: sqlite3.Connection) -> dict[int, str]:
    """Each library set aside or not there when last looked at, with why,
    for an admin's badge (library_folders.is_away)."""
    return {
        library.id: library_folders.refusal(conn, library, "shown to viewers", ask="never").sentence or ""
        for library in library_folders.folders(conn)
        if library_folders.is_away(library)
    }


def _pack_library(conn: sqlite3.Connection, pack: sqlite3.Row, session) -> library_folders.LibraryFolder | None:
    """The library an admin is told a pack is in, once there is more than
    one; None otherwise."""
    if session["role"] != "admin":
        return None
    if not plan_move.several_libraries(conn):
        return None
    return library_folders.folder_of(conn, pack)


def _browse_only_libraries(conn: sqlite3.Connection) -> dict[int, str]:
    """Each library that cannot be written, with its sentence: a read of
    a few rows for a page of cards, and the share asked only about a
    library already known not to be writable (library_folders.refusal,
    ask="if refused")."""
    refusals = {}
    for library in library_folders.folders(conn):
        refused = library_folders.refusal(conn, library, _FOLDER_MOVES, ask="if refused")
        if refused:
            refusals[library.id] = refused.sentence
    return refusals


def _rerender_thumbnail_for_orientation(
    request: Request,
    conn: sqlite3.Connection,
    config: Config,
    pack: sqlite3.Row,
    model: sqlite3.Row,
    code: str | None,
) -> None:
    """Re-render one model's thumbnail with a just-saved orientation, in
    the kept spawn worker, and record it: the save waits for
    the new picture.

    Best-effort by design: a format with no mesh route is not turned at
    all (the admin is never shown the controls for it), a model past the
    render ceiling is left as it is rather than sent to a worker that
    cannot hold it (the same ceiling the thumbnail backfill uses), and a
    render that fails or whose worker is killed leaves the existing
    picture untouched. In every one of those the DB correction still
    holds, so the 3D view is right even when the thumbnail waits.
    """
    ext = model["ext"]
    if not mesh_export.can_convert(ext):
        return
    config = settings.apply(config, conn)  # the Settings page's render limit
    if (
        (limit := config.model_limit())  # measured now
        and render_cost_bytes(ext, model["size_bytes"]) > limit
    ):
        return
    model_path = Path(pack["stl_out_path"]) / model["relative_path"]
    # Whether this model's full-size preview is one the ARCHIVE carried
    # in. Asked here, where the connection is: the worker gets a bool.
    keep_existing = library_db.preview_is_authors(conn, pack["id"], model["relative_path"])
    # Its preview's name, as the backfill names a model's first.
    by_name = bool(library_db.name_first_preview(conn, model, thumbnailing.RENDERABLE_EXTS)["preview_by_name"])
    library = library_folders.folder_of(conn, pack)
    try:
        render = request.app.state.thumbnail_renderer.render(
            config,
            model_path,
            code,
            keep_existing,
            by_name=by_name,
            library_root=None if library is None else library.path,
            # As last found: a share found read-only only at the write owes its
            # preview the same way.
            read_only=library is not None and library.read_only,
        )
    except Exception:  # noqa: BLE001 - the orientation is saved; only the picture waits
        # Raised through the worker's .result() after the orientation row was
        # saved, it used to be a 500 for a save that had worked. The old
        # picture stays, as for any render that fails.
        logger.exception("could not re-render model %s with its new orientation", model["id"])
        return
    # Only replace the stored picture when a new one actually came back:
    # a failed or killed render must not delete the thumbnail the model
    # already had (library_db.replace_thumbnail deletes then inserts).
    if render.image is not None:
        library_db.replace_thumbnail(
            conn,
            model["id"],
            render.image,
            preview_owed=render.preview_owed,
            preview_written=render.preview_written,
            # Owed to a library that cannot be written now: the one there
            # shows the model before this turn.
            preview_stale=render.preview_owed and not keep_existing,
            draw_seconds=render.draw_seconds,
        )


#: A turned model's picture being drawn, as the libraries' lock names it.
_TURNING = "a turned model being drawn"


@router.post("/packs/{pack_id}/models/{model_id}/orientation")
def set_model_orientation(
    pack_id: int,
    model_id: int,
    request: Request,
    # The signed-permutation matrix code (omnichest3d.orientation), or ""
    # for identity - no correction. Aliased so the form field is
    # `orientation` without the parameter shadowing the imported module.
    orientation_code: str = Form("", alias="orientation"),
    q: str = Form(""),
    folder: str | None = Form(None),
    # Admin-only, unlike the print-technology and printed-status edits
    # beside it: an orientation is a shared library correction every
    # viewer sees, gated like Choose cover / Rename / Delete.
    # require_admin depends on require_user, so it still yields the
    # session.
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    config: Config = Depends(get_config),
    lock: LibraryLock = Depends(get_library_lock),
):
    """Save an admin's per-model orientation correction and re-render its
    thumbnail.

    The save is a scripted POST from the 3D viewer (webui/static/viewer.js),
    not a form, so the CSRF token travels in the body it sends, where the
    admin guard's check reads it - neither is optional because the request
    comes from JavaScript.

    Returns the re-rendered row, so the viewer's Save can swap `#model-{id}`
    and the corrected picture appears without a reload. There is no no-JS
    path: the 3D view the controls live in needs JavaScript anyway.
    """
    model = _model_in_pack(conn, pack_id, model_id, session)
    pack = _pack_for(conn, pack_id, session)

    code = orientation_code.strip()
    if code:
        try:
            matrix = orientation.from_code(code)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid orientation") from None
        if not orientation.is_valid(matrix):
            raise HTTPException(status_code=400, detail="Invalid orientation")
    stored = orientation.canonical_or_none(code)

    # Only re-render when the orientation actually changed: a no-op save
    # (Save pressed with nothing turned) should not spend the worker
    # redrawing the same picture. `model` was read before the update, so
    # its orientation is the previous value.
    turned = stored != model["orientation"]
    if turned:
        # Its picture is drawn into the pack's folder, which must stay
        # where it is meanwhile (LibraryLock.take_alone).
        blocked_by = lock.start_reading(_TURNING)
        if blocked_by is not None:
            raise HTTPException(status_code=409, detail=lib_lock.not_while(blocked_by))
    try:
        library_db.set_model_orientation(conn, model_id, stored)
        if turned:
            _rerender_thumbnail_for_orientation(request, conn, config, pack, model, stored)
    finally:
        if turned:
            lock.stop_reading(_TURNING)
    # A plain row (not the editing state): the viewer swaps it into the
    # list and the fresh generated_at revalidates the thumbnail.
    return _render_row(request, conn, pack_id, model_id, q, folder, session, editing=0)


@router.get("/packs/{pack_id}/models/{model_id}/thumb")
def model_thumb_cell(
    pack_id: int,
    model_id: int,
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """One model's thumbnail cell on the pack page, as it asks for itself
    while the thumbnails running now will draw it: the picture once it is
    stored, and no asking again; the placeholder, asking again, while it
    is still on its way; the placeholder alone once nothing will draw it -
    its drawing failed, or the thumbnails stopped. The model's picture as
    the deletion pop-ups read it, one row, not the pack's."""
    _model_in_pack(conn, pack_id, model_id, session)
    pack = _pack_for(conn, pack_id, session)
    model = library_db.models_shown_for_deletion(conn, pack_id, model_ids=[model_id])[0]
    return render(
        request,
        "partials/model_thumb_cell.html",
        {
            "pack": pack,
            "model": model,
            "drawing": _drawing_now(request, conn, pack),
            "thumb_url": lambda one: f"/packs/{pack_id}/models/{one}/thumb",
            # Its id written even once it asks no more, so base.html finds
            # the cell the answer replaces.
            "answering": True,
        },
    )


@router.get("/packs/{pack_id}/models/{model_id}/edit")
def edit_model_row(
    pack_id: int,
    model_id: int,
    request: Request,
    q: str = "",
    folder: str | None = None,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """One row, with its controls open. The controls exist only for the
    row being edited, which is what removes roughly 80,000 elements from
    the biggest real pack's page.

    With JavaScript off the Edit link is a plain link to the pack page
    carrying `edit=`, so this endpoint is never reached at all - which is
    why it answers with a row fragment and nothing else.
    """
    _model_in_pack(conn, pack_id, model_id, session)
    return _render_row(request, conn, pack_id, model_id, q, folder, session, editing=model_id)


@router.get("/packs/{pack_id}/models/{model_id}/open-menu")
def open_model_menu(
    pack_id: int,
    model_id: int,
    request: Request,
    q: str = "",
    folder: str | None = None,
    # The same endpoint shuts the menu again, so the link in the cell can
    # keep its place and only change its word.
    close: int = 0,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """One row, with its "Open in ..." menu open or shut - the twin of
    edit_model_row above, for the same reason: a menu listing every
    slicer on every row would put it back in all 80,000 elements.

    It offers nothing the open route would not accept; refusing is still
    that route's job, and this one only decides what is worth drawing a
    button for.
    """
    _model_in_pack(conn, pack_id, model_id, session)
    return _render_row(
        request, conn, pack_id, model_id, q, folder, session, editing=0, opening=0 if close else model_id
    )


#: The pack list filtered to the shared wishlist, where the header's
#: Wishlist link goes, as My Favorites is the list filtered to
#: `fav:yes`, with the same thumbnails and filtering controls.
WISHLIST_SEARCH = "wish:yes"


@router.get("/wishlist")
def wishlist(session=Depends(require_user)):
    """The page that was a flat list of names is the pack list now, so
    an old bookmark lands there."""
    return RedirectResponse(_list_url(WISHLIST_SEARCH), status_code=303)
