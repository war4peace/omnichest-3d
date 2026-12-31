"""What was printed, on screen.

The print archive's pages (architecture.md, "The print archive"). Its own module
rather than more of routes_library.py, on the same split-by-concern rule app.py
already follows: a print job is not a pack, and nothing here reads or writes one.

WHAT THIS DELIBERATELY DOES NOT DO: set `printed_status`.

A print file never fills in `printed_status`. `printed_status` is Successful /
Failed / None - a judgement about how a print CAME OUT - and a `.gcode` is
evidence that a plate was sliced and almost certainly run, which is a different
fact. A failed print leaves exactly the same file behind as a good one. So the
evidence is shown BESIDE the status rather than written into it: the model row
gains a "printed 3x" link, and what that means is the user's to say. Writing it
would claim a success nobody saw, in the one place a user would be least likely to
check.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, Response

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution.print_runs import describe_outcome
from omnichest3d.rendering import encode
from omnichest3d.report.render import format_duration_coarse
from omnichest3d.webui import notices, print_archive_panel, print_file, routes_open
from omnichest3d.webui.admin_common import _busy_notice
from omnichest3d.webui.deps import (
    get_config,
    get_db,
    get_library_lock,
    get_print_archive_jobs,
    page_number,
    require_admin,
    require_user,
    sees_hidden,
)
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.pipeline_jobs import PipelineJobRunner
from omnichest3d.webui.http_cache import cache_headers, client_already_has, not_modified
from omnichest3d.webui.search_query import glob_to_like, split_terms
from omnichest3d.webui.templating import render

router = APIRouter(route_class=FormRoute)

#: Jobs per page. Larger than the pack list's 24 because a row here is a
#: line rather than a card, and smaller than the model list's 200
#: because each row carries a preview image.
PRINT_JOB_PAGE_SIZE = 60


def _duration(seconds: int | None) -> str:
    return format_duration_coarse(seconds) if seconds else ""


def _job_view(row: sqlite3.Row) -> dict:
    """One job as the template wants it. Formatting lives here rather
    than in Jinja because "3h 46m" is a Python function this project
    already has, and a second implementation in a template would drift
    from the CLI's."""
    return {
        "row": row,
        "name": row["path"].rsplit("/", 1)[-1],
        "duration": _duration(row["print_seconds"]),
    }


#: What each column header sorts by, and what it is called. The order
#: is the table's own, so a header cannot exist without a key or a key
#: without a header.
SORT_COLUMNS = (
    ("name", "Job"),
    ("printer", "Printer"),
    ("time", "Time"),
    ("material", "Material"),
    ("weight", "Weight"),
    ("sliced", "Sliced"),
)

#: Only the technology box relabels its values - a filament called
#: "fdm" would otherwise come back shouting.
_TECHNOLOGY_LABELS = {"fdm": "FDM", "resin": "Resin"}


def _prints_url(
    q: str = "",
    technology: str = "",
    filament: str = "",
    printer: str = "",
    sort: str = "",
    *,
    page: int = 1,
    chunk: bool = False,
) -> str:
    """Every link the page draws, built in one place so the sentinel's
    chunk URL, the filter form and a sort header cannot drift apart
    about what is being looked at."""
    fields = {"q": q, "technology": technology, "filament": filament, "printer": printer}
    fields = {key: value for key, value in fields.items() if value}
    if sort and sort != library_db.DEFAULT_PRINT_JOB_SORT:
        fields["sort"] = sort
    if page > 1:
        fields["page"] = str(page)
    if chunk:
        fields["chunk"] = "1"
    return "/prints" + (f"?{urlencode(fields)}" if fields else "")


def _facets(
    conn: sqlite3.Connection, filters: dict, column: str, key: str, labels: dict[str, str] | None = None
) -> list[dict]:
    """One filter box's options, counted inside the OTHER two boxes.

    `key` is the filter this column answers, and dropping it is the
    whole point: a box that filtered on itself would offer only the
    value already chosen. Pairing the column with its key is this
    function's job because library_db cannot check it - they are
    different words for the same dimension.

    A chosen value that the other filters leave with nothing still comes
    back, at zero: Resin and PETG select no jobs at all, and a box that
    quietly showed "All" while the URL still filtered would be lying
    about what is on screen.
    """
    labels = labels or {}
    others = {name: value for name, value in filters.items() if name != key}
    rows = library_db.print_job_facets(conn, column, **others)
    options = [
        {"value": row["value"], "label": labels.get(row["value"], row["value"]), "n": row["n"]} for row in rows
    ]
    chosen = filters.get(key)
    if chosen and not any(option["value"] == chosen for option in options):
        options.append({"value": chosen, "label": labels.get(chosen, chosen), "n": 0})
    return options


@router.get("/prints")
def prints(
    request: Request,
    q: str = "",
    printer: str = "",
    filament: str = "",
    technology: str = "",
    sort: str | None = None,
    page: int = 1,
    # Set by the sentinel at the end of the table, which asks for the
    # next chunk of rows rather than a whole page. The two differ in
    # what comes back, not in what is queried.
    chunk: int = 0,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
    config: Config = Depends(get_config),
    print_archive_jobs: PipelineJobRunner = Depends(get_print_archive_jobs),
):
    """The print archive: every job, newest first, filterable, sortable.

    Visible to every account rather than admins only, on the same
    reasoning as the wishlist: this is library content a household
    browses, not an operator action. The two things on it that change
    data are an admin's alone: settling an ambiguous object, and the
    scan that reads the print archive, with its panel
    (webui/print_archive_panel.py).
    """
    page = page_number(page, PRINT_JOB_PAGE_SIZE)
    sort = library_db.normalize_print_job_sort(sort)
    terms = [glob_to_like(term) for term in split_terms(q)]
    filters = {
        "printer": printer or None,
        "filament": filament or None,
        "technology": technology or None,
        "name_terms": terms,
        # A hidden pack's prints are an admin's alone, as the pack is.
        "include_hidden": sees_hidden(session),
    }
    # One row more than fits, which is how the sentinel knows whether to
    # ask for another chunk - cheaper than a second COUNT, and right
    # even when the archive is re-scanned between chunks.
    jobs = library_db.list_print_jobs(
        conn, sort=sort, limit=PRINT_JOB_PAGE_SIZE + 1, offset=(page - 1) * PRINT_JOB_PAGE_SIZE, **filters
    )
    has_more = len(jobs) > PRINT_JOB_PAGE_SIZE
    jobs = jobs[:PRINT_JOB_PAGE_SIZE]

    context = {
        "jobs": [_job_view(row) for row in jobs],
        "page": page,
        "next_url": _prints_url(q, technology, filament, printer, sort, page=page + 1, chunk=True)
        if has_more
        else None,
        "next_page_url": _prints_url(q, technology, filament, printer, sort, page=page + 1)
        if has_more
        else None,
        "user": session,
    }
    if chunk:
        # Just the rows and the next sentinel: htmx swaps this in place
        # of the sentinel row that asked for it, so it lands inside the
        # table body.
        return render(request, "partials/print_job_rows.html", context)

    totals = library_db.print_job_totals(conn, include_hidden=sees_hidden(session))
    context |= {
        "matching": library_db.count_print_jobs_matching(conn, **filters),
        "totals": totals,
        "total_time": _duration(totals["seconds"]),
        "technologies": _facets(conn, filters, "technology", "technology", _TECHNOLOGY_LABELS),
        "filaments": _facets(conn, filters, "filament_type", "filament"),
        "printers": _facets(conn, filters, "printer_profile", "printer"),
        "q": q,
        "printer": printer,
        "filament": filament,
        "technology": technology,
        "sort": sort,
        "sort_key": sort.lstrip("-"),
        "sort_direction": library_db.print_job_sort_direction(sort),
        "sort_columns": SORT_COLUMNS,
        # A header click sorts by that column, and clicking the one
        # already sorted reverses it - the same rule the pack list's
        # sort chips follow.
        "sort_url": lambda key: _prints_url(
            q, technology, filament, printer, f"-{key}" if sort == key else key
        ),
        # Reset clears the three boxes and nothing else: the search text
        # and the order are not what "All" is about.
        "reset_url": _prints_url(q, sort=sort),
        "waiting": len(library_db.list_ambiguous_print_job_objects(conn, include_hidden=sees_hidden(session))),
    }
    if session["role"] == "admin":
        # What the press that brought the admin here said
        # (webui/notices.py), once: a second press while the scan runs.
        busy = notices.taken(request).get("busy", "")
        context |= print_archive_panel.context(conn, config, print_archive_jobs) | {
            "busy_notice": _busy_notice(
                request.app.state, busy, {print_archive_panel.KEY: print_archive_jobs}, get_library_lock(request)
            )
            if busy
            else None,
        }
    return render(request, "prints.html", context)


def _project_of(conn: sqlite3.Connection, session, print_job_id: int):
    """The project a saved print's colours went to, with its pack, as a
    viewer may see it: None when there is none, or it is hidden."""
    row = conn.execute(
        "SELECT m.id, m.pack_id, m.relative_path FROM print_job_projects p JOIN models m ON m.id = p.model_id "
        "WHERE p.print_job_id = ?",
        (print_job_id,),
    ).fetchone()
    if row is None or library_db.get_visible_pack(conn, row["pack_id"], include_hidden=sees_hidden(session)) is None:
        return None
    return row


def _job_for(conn: sqlite3.Connection, print_job_id: int, session) -> sqlite3.Row:
    """The print, as this account may see it. One in the folder of a hidden
    pack is no print to a viewer: its path names the pack."""
    job = library_db.get_visible_print_job(conn, print_job_id, include_hidden=sees_hidden(session))
    if job is None:
        raise HTTPException(status_code=404, detail="No such print job")
    return job


@router.get("/prints/{print_job_id}")
def print_job_detail(
    print_job_id: int,
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    job = _job_for(conn, print_job_id, session)
    objects = []
    for row in library_db.list_print_job_objects(conn, print_job_id):
        # get_visible_pack, not get_pack: a pack an admin has hidden must
        # not be named to a viewer here any more than on its own page
        # (library_db.visible_to_viewers_sql - "a hidden pack reachable by
        # typing its id is not hidden").
        pack = (
            library_db.get_visible_pack(conn, row["pack_id"], include_hidden=sees_hidden(session))
            if row["pack_id"]
            else None
        )
        objects.append(
            {
                "row": row,
                "pack": pack,
                # To a viewer a hidden pack reads exactly as an absent one,
                # which is what hiding means everywhere else - and not as
                # "you said it is not in the library", which a confirmed
                # link to it would otherwise fall through to.
                "hidden": row["pack_id"] is not None and pack is None,
                # Only for the ones a person still has to settle: the
                # candidate lookup is a scan of `models`, and running it
                # for every row of a twelve-object plate would be twelve
                # scans to draw eleven things nobody is choosing.
                "candidates": (
                    library_db.candidate_packs_for_object(conn, row["name"])
                    if row["link_state"] == "ambiguous"
                    else []
                ),
            }
        )
    settings = library_db.print_job_settings(conn, print_job_id)
    return render(
        request,
        "print_detail.html",
        {
            "job": job,
            # A sliced 3MF's filaments, and the project its colours went
            # to.
            "filaments": library_db.print_job_filaments(conn, print_job_id),
            "project": _project_of(conn, session, print_job_id),
            "name": job["path"].rsplit("/", 1)[-1],
            "duration": _duration(job["print_seconds"]),
            "objects": objects,
            # Both shapes of the same dict. The table below wants it
            # sorted and whole; the resin facts above it want three keys
            # by name, and a resin job keeps its exposure there rather
            # than in a column of its own - see library_db's print_jobs
            # comment on which facts earn a column (the ones the list
            # page filters, sorts or totals) and which are settings.
            "settings": sorted(settings.items()),
            "setting": settings,
            "has_preview": library_db.print_job_preview_generated_at(conn, print_job_id) is not None,
            "runs": [
                {"row": run, "outcome": describe_outcome(run["status"]), "duration": _duration(run["print_seconds"])}
                for run in library_db.list_print_runs_for_job(conn, print_job_id)
            ],
            # Open folder, for an account with a computer to open it on.
            "paired": routes_open.has_computer(conn, session),
            "user": session,
        },
    )


@router.get("/prints/{print_job_id}/download")
def download_print(
    print_job_id: int,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
    config: Config = Depends(get_config),
):
    """The sliced file, as it is on the disk. The page hands the file to the
    reader's computer and to no printer: the tool only reads from printers."""
    job = _job_for(conn, print_job_id, session)
    try:
        file = print_file.find(conn, config, job, to="download")
    except print_file.PrintFileRefused as refused:
        raise HTTPException(status_code=refused.status, detail=refused.message) from None
    return FileResponse(file.path, filename=Path(job["path"]).name, media_type="application/octet-stream")


@router.get("/print-previews/{print_job_id}")
def print_job_preview(
    print_job_id: int,
    request: Request,
    session=Depends(require_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The plate render the slicer wrote into the file.

    Validator before bytes, like /thumbnails/{model_id}: a page of this
    is 60 images, and on a revalidated load none of them should reach a
    BLOB column. No Cache-Control on the 404 for the same reason that
    one has none - a job with no preview yet is ordinary, and a 404 held
    for a week would outlive the scan that fixes it.
    """
    _job_for(conn, print_job_id, session)
    generated_at = library_db.print_job_preview_generated_at(conn, print_job_id)
    if generated_at is None:
        raise HTTPException(status_code=404, detail="No preview for this print job")

    etag = f'"{generated_at}"'
    if client_already_has(request, etag):
        return not_modified(etag)

    data = library_db.get_print_job_preview(conn, print_job_id)
    if data is None:
        raise HTTPException(status_code=404, detail="No preview for this print job")
    return Response(content=data, media_type=encode.image_media_type(data), headers=cache_headers(etag))


@router.post("/prints/{print_job_id}/objects/{object_id}/link")
def set_print_job_object_link(
    print_job_id: int,
    object_id: int,
    pack_id: int = Form(0),
    model_id: int = Form(0),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Settle one ambiguous object, or unsettle one already settled.

    Admin-only: this writes a fact the whole household then reads off a
    model page, and it is the one action on these pages that is not a
    view.

    `pack_id = 0` means "none of these", which has to be offerable -
    `Base.stl` matching 1,272 packs does not mean one of them is right,
    and a chooser that can only say yes would push a person into
    guessing. Both answers set `confirmed_at`, which is what stops the
    linker revisiting either: schema 22 exists because that combination
    - a person's answer whose outcome is "no pack" - had nowhere to live
    when provenance was a value of the outcome column.
    """
    row = conn.execute(
        "SELECT id FROM print_job_objects WHERE id = ? AND print_job_id = ?",
        (object_id, print_job_id),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="No such object on this print job")

    library_db.set_print_job_object_link(
        conn,
        object_id,
        model_id=model_id or None,
        pack_id=pack_id or None,
        link_state=library_db.UNIQUE_LINK if pack_id else library_db.UNMATCHED_LINK,
        confirmed=True,
    )
    return RedirectResponse(f"/prints/{print_job_id}", status_code=303)
