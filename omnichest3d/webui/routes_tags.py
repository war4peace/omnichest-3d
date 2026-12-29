"""The Tags page: one page, what it offers decided by the reader's role
(architecture.md, "Print technology, printed status, marks").

**Both roles need the same view and they need it in the same place.** A
rename is a vocabulary action whichever account performs it, so there is
one page rather than a viewer's and an admin's: everybody sees every tag
and how many packs carry it, a viewer renames what they minted while it
is still theirs alone and restores what they have hidden, and an admin
also merges, renames anything and deletes from every pack.

**Nothing that acts on one pack lives here, and nothing that acts on the
whole vocabulary lives on a pack page.** Deleting a tag from every pack
is an administrative task, and that line is what keeps a chip's small `x`
from ever being one click away from emptying a tag out of the library.
"""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse

from omnichest3d import deletions, library_db
from omnichest3d.webui.admin_common import safe_back
from omnichest3d.webui.deps import get_db, require_admin, require_user, sees_hidden
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.routes_library import selection_consumed
from omnichest3d.webui.templating import render

router = APIRouter(route_class=FormRoute)


def _tags_page(request: Request, conn: sqlite3.Connection, session, error: str = ""):
    is_admin = session["role"] == "admin"
    rows = library_db.list_tags(conn, user_id=session["user_id"])
    return render(
        request,
        "tags.html",
        {
            "tags": [
                {
                    "id": row["id"],
                    "name": row["name"],
                    "author": row["author"],
                    "pack_count": row["pack_count"],
                    "mine": bool(row["mine"]),
                    "shared": bool(row["shared"]),
                    # Computed here, once, rather than re-derived in the
                    # template: the page does not only enable or disable
                    # the control, it says which side of the line the tag
                    # is on, and the two must not be able to disagree.
                    "may_rename": is_admin or (bool(row["mine"]) and not bool(row["shared"])),
                    # Unowned, not "added by nobody": the account that
                    # minted it has been deleted, and an admin can give
                    # the tag an owner again.
                    "unowned": row["created_by"] is None,
                }
                for row in rows
            ],
            "hidden_tags": library_db.hidden_tags_for_user(conn, session["user_id"]),
            "is_admin": is_admin,
            # A <select> per unowned row is safe where a per-row tag
            # <select> was not: a household has a handful of accounts,
            # not the 500 tags that made that an N-squared page.
            # Disabled accounts are left out - handing a tag to somebody
            # who cannot sign in gives it to nobody.
            "accounts": [row for row in library_db.list_users(conn) if row["status"] == "active"] if is_admin else [],
            "error": error,
            "user": session,
        },
    )


@router.get("/tags")
def tags_page(
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    return _tags_page(request, conn, session)


def _tag_or_404(conn: sqlite3.Connection, tag_id: int) -> sqlite3.Row:
    tag = library_db.get_tag(conn, tag_id)
    if tag is None:
        raise HTTPException(status_code=404, detail="No such tag")
    return tag


def _visible_selection(conn: sqlite3.Connection, session, pack_ids: list[int]) -> list:
    """The selected packs this account may see - the rule the dock's Show
    carries (routes_library.selection_view): without it a viewer could
    name, and tag, every hidden pack by id."""
    return library_db.selected_pack_rows(conn, pack_ids, include_hidden=sees_hidden(session))


def _bulk_form(
    request: Request,
    conn: sqlite3.Connection,
    session,
    *,
    pack_ids: list[int],
    name: str = "",
    error: str = "",
):
    # The Show route's own call: a pack hidden from viewers is not named
    # to one by being ticked, and an id the account cannot see - deleted,
    # merged away, or hidden - is handed back as stale, so the dock's
    # count stops including it.
    rows = _visible_selection(conn, session, pack_ids)
    shown = {row["id"] for row in rows}
    return render(
        request,
        "tags_bulk.html",
        {
            "packs": rows,
            "pack_ids": sorted(shown),
            "stale": sorted({pack_id for pack_id in pack_ids if pack_id not in shown}),
            "tag_vocabulary": library_db.tag_names(conn),
            "name": name,
            "is_admin": session["role"] == "admin",
            "back": safe_back(request.query_params.get("back", "/packs")),
            "error": error,
            "user": session,
        },
    )


@router.get("/tags/bulk")
def bulk_tag_form(
    request: Request,
    ids: list[int] = Query(default=[]),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Tagging a SELECTION, which is what makes this usable at all.

    A disagreement is usually about a word rather than one pack: escaping
    a tag somebody put on 300 packs would otherwise be 300 clicks. So a
    reader searches for the tag - `in:` and `tag:` already do that - ticks
    what they mean, and acts on the lot.

    Viewer-level, like the rest of tagging. The dock already mixes the
    two levels in one form: favouriting is everybody's and Change
    category is not.
    """
    return _bulk_form(request, conn, session, pack_ids=ids)


@router.post("/tags/bulk")
def bulk_tag_apply(
    request: Request,
    ids: list[int] = Form(default=[]),
    name: str = Form(""),
    action: str = Form("add"),
    back: str = Form("/packs"),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """One statement, one transaction, no preview and no library lock.

    **That is the whole difference from Change category…**, which has a
    form, a preview, a re-plan at apply time, the library lock and a page
    of its own for a partial failure - all of it because that operation
    moves folders and can stop half way. Nothing here touches a file:
    adding is an `INSERT OR IGNORE`, and removing is a `DELETE`. It
    either happens or it does not, and the button beside it undoes it.
    """
    # Only what this account may see is written to; the form never offered
    # the rest, but a form is not the only thing that can post.
    ids = [row["id"] for row in _visible_selection(conn, session, ids)]
    # Several at once, a comma between them (library_db.split_typed_tags)
    # - all of them checked before any is written, so a refusal leaves the
    # selection exactly as it was and the form says which name was wrong.
    tags = library_db.list_tags(conn)
    wanted = []
    try:
        for piece in library_db.split_typed_tags(name, [row["name"] for row in tags]) or [name]:
            wanted.append(library_db.normalize_tag_name(piece))
    except library_db.TagRefused as refusal:
        return _bulk_form(request, conn, session, pack_ids=ids, name=name, error=str(refusal))

    if action == "add":
        for tag_name in wanted:
            library_db.add_tag_to_packs(conn, ids, tag_name, user_id=session["user_id"])
        return RedirectResponse(selection_consumed(safe_back(back)), status_code=303)

    by_name = {row["name"].lower(): row for row in tags}
    missing = [tag_name for tag_name in wanted if tag_name.lower() not in by_name]
    if missing:
        return _bulk_form(
            request, conn, session, pack_ids=ids, name=name,
            error=f"No tag called {missing[0]!r} exists, so there is nothing to remove.",
        )
    for tag_name in wanted:
        tag = by_name[tag_name.lower()]
        if session["role"] == "admin":
            # The one bulk write that really removes rows. A viewer's
            # equivalent below leaves them exactly where they are.
            library_db.remove_tag_from_packs(conn, ids, tag["id"])
        else:
            library_db.hide_tag_for_user(conn, session["user_id"], ids, tag["id"])
    return RedirectResponse(selection_consumed(safe_back(back)), status_code=303)


@router.post("/tags/{tag_id}/adopt")
def adopt_tag(
    tag_id: int,
    request: Request,
    owner: int = Form(...),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Gives an unowned tag an owner - the admin doing it, or a viewer.

    **Admin-only, including adopting for yourself.** A viewer who could
    claim any unowned tag could grant themselves rename rights over
    vocabulary somebody else built, which is the one thing the rename
    rule exists to prevent (ruling 4).

    A tag becomes unowned exactly one way: the account that invented it
    was deleted. Everything it is on stays exactly where it is - this
    changes who may rename it, and nothing else.
    """
    _tag_or_404(conn, tag_id)
    if conn.execute("SELECT 1 FROM users WHERE id = ? AND status = 'active'", (owner,)).fetchone() is None:
        return _tags_page(request, conn, session, "That account is not one that can own a tag.")
    try:
        library_db.adopt_tag(conn, tag_id, owner)
    except library_db.TagRefused as refusal:
        return _tags_page(request, conn, session, str(refusal))
    return RedirectResponse("/tags", status_code=303)


@router.post("/tags/{tag_id}/rename")
def rename_tag(
    tag_id: int,
    request: Request,
    name: str = Form(""),
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Rename a tag - a viewer's only vocabulary power, and a narrow one.

    A viewer may rename a tag they minted **while nobody else has
    attached it to anything**, which is enough to correct a typing
    mistake. From then on only an admin may. A name is one shared row, so
    a rename reaches every pack and every account that sees it - which is
    fine for a word only its author has used, and is editing everybody's
    work the moment it is not.

    Renaming onto a name that already exists MERGES into it rather than
    failing: `tags` is UNIQUE on (kind, name), and refusing would refuse
    the one rename a vocabulary most needs - `Wahrammer 40K` when the
    right spelling is already there.
    """
    _tag_or_404(conn, tag_id)
    if session["role"] != "admin" and not library_db.viewer_may_rename(conn, tag_id, session["user_id"]):
        return _tags_page(
            request,
            conn,
            session,
            "Somebody else has used that tag, so only an admin can rename it now.",
        )
    try:
        library_db.rename_tag(conn, tag_id, name)
    except library_db.TagRefused as refusal:
        return _tags_page(request, conn, session, str(refusal))
    return RedirectResponse("/tags", status_code=303)


@router.post("/tags/{tag_id}/restore")
def restore_tag(
    tag_id: int,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Show a tag this reader had hidden, everywhere they hid it. The
    per-pack ghost chip does one pack; this does the lot, which is what
    a reader who hid a word across the library actually wants back."""
    library_db.unhide_tag_for_user(conn, session["user_id"], tag_id)
    return RedirectResponse("/tags", status_code=303)


@router.post("/tags/{tag_id}/merge")
def merge_tag(
    tag_id: int,
    request: Request,
    into: str = Form(""),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Fold one tag into another. Admin-only: it rewrites what everybody
    else typed, and the packs of both tags end up under one name.

    The destination arrives as a NAME typed against the page's shared
    datalist rather than as an id from a per-row <select>: one select
    per row is the whole vocabulary rendered once per tag, and this
    WebUI has already shipped a 76 MB page that way once.
    """
    _tag_or_404(conn, tag_id)
    try:
        wanted = library_db.normalize_tag_name(into)
    except library_db.TagRefused as refusal:
        return _tags_page(request, conn, session, str(refusal))
    destination = next((row for row in library_db.list_tags(conn) if row["name"].lower() == wanted.lower()), None)
    if destination is None:
        # Deliberately not "create it and merge": a merge is for two
        # names that already exist, and a typo here would quietly invent
        # a third rather than joining the two.
        return _tags_page(request, conn, session, f"There is no tag called {wanted!r} to merge into.")
    library_db.merge_tags(conn, tag_id, destination["id"])
    return RedirectResponse("/tags", status_code=303)


@router.get("/tags/{tag_id}/delete/confirm")
def confirm_delete_tag(
    tag_id: int,
    request: Request,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The page that stands between a tag and every pack carrying it.

    A tag on no packs is deleted from the list with no ceremony - there
    is nothing to lose. One that packs still carry asks first, the only
    tag operation that does: every other one is reversible with the
    control beside it, and this one takes a word out of other people's
    libraries.
    """
    tag = _tag_or_404(conn, tag_id)
    carried = conn.execute("SELECT COUNT(*) FROM pack_tags WHERE tag_id = ?", (tag_id,)).fetchone()[0]
    return render(
        request,
        "admin/tag_delete_confirm.html",
        {"tag": tag, "carried": carried, "user": session},
    )


@router.post("/tags/{tag_id}/delete")
def delete_tag(
    tag_id: int,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    tag = _tag_or_404(conn, tag_id)
    carried = library_db.delete_tag(conn, tag_id)
    deletions.log.info(
        "%s deleted the tag “%s” (tag %d), which %d pack(s) carried",
        session["display_name"],
        tag["name"],
        tag_id,
        carried,
    )
    return RedirectResponse("/tags", status_code=303)
