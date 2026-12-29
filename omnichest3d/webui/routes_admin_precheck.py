"""The pre-check report's editable cells: naming a pack before it
becomes a folder, and saying that several archives are one pack.

Both write a file beside the report rather than the database
(`planning/name_overrides.py`, `planning/pack_sets.py`), because nothing
has been accepted yet - the operator is editing a plan.
"""

from __future__ import annotations

import contextlib
import functools
import html as html_lib
import json
import sqlite3
import threading
from collections.abc import Iterable, Sequence
from dataclasses import replace as dataclasses_replace
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.constants import (
    PREVIEW_SIZE_PX,
    THUMBNAIL_SIZE_PX,
    UNSORTED_CATEGORY_NAME,
)
from omnichest3d.discovery.scanner import sidecar_kind
from omnichest3d.execution import covers
from omnichest3d.paths import category_key, ensure_within
from omnichest3d.planning.dryrun import (
    DUPLICATE_NOTE_END,
    apply_technology_choices,
    describe_pack_sets,
    duplicate_note,
    find_duplicate_destinations,
    folder_key,
    give_library,
    makes_a_folder,
    number_set_members_apart,
    replan_pack_sets,
    summarize,
    what_is_on_the_name,
    with_overlap_choice,
)
from omnichest3d.planning import (
    content_verdict,
    cover_choices,
    delete_choices,
    library_choice,
    name_overrides,
    overlap_choices,
    pack_categories,
    pack_libraries,
    pack_sets,
    pack_tags,
    pack_technologies,
)
from omnichest3d.planning.destination import resolve_destination
from omnichest3d.library_db.tags import TagRefused
from omnichest3d.report.models import (
    SETTLED_BY_A_NAME,
    ContentMatch,
    DryRunReport,
    IntakeUnitPlan,
    NeedsAttentionReason,
    PackSetPlan,
    RunReport,
    UnitOutcome,
)
from omnichest3d.report.render import (
    PLANNED_ROW,
    RefusedName,
    becomes_its_own_pack,
    cover_candidates,
    cover_of_cell_id,
    deletable_picture,
    deletable_unrecognized,
    format_size,
    held_by_its_name,
    is_cover_media,
    pack_set_notes,
    picture_of,
    pictures_go_first,
    placed_pictures,
    precheck_id,
    render_cover_of_cell,
    render_deletion_cell,
    library_column,
    render_dry_run_html,
    render_dry_run_notes_html,
    render_dry_run_summary_html,
    render_library_cell,
    render_name_cell,
    render_pack_set_category_cell,
    render_pack_set_cell,
    render_pack_set_library_cell,
    render_pack_set_state,
    render_pack_set_tags_cell,
    render_pack_set_technology_cell,
    render_category_cell,
    render_overlap_cell,
    render_pack_sets_html,
    render_run_summary_html,
    render_tags_cell,
    render_technology_cell,
)
from omnichest3d.webui.auth import (
    csrf_token_for,
)
from omnichest3d.webui.http_cache import cache_headers, client_already_has, not_modified
from omnichest3d.webui import import_tabs, notices, precheck_posters
from omnichest3d.naming.marketing_strings import load_with_override
from omnichest3d.rendering import file_kind
from omnichest3d.webui.deps import (
    get_config,
    get_db,
    get_download_deletions,
    get_library_lock,
    get_pipeline_jobs,
    require_admin,
)
from omnichest3d.webui.held_deletions import (
    DELETED,
    DownloadDeletions,
    can_be_deleted_now,
    is_the_packs_archive,
    needs_confirmation,
)
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.library_lock import LibraryLock
from omnichest3d.webui.pipeline_jobs import PipelineJobRunner
from omnichest3d.webui.templating import render


# Every route below declares Depends(require_admin) itself, exactly
# as it did when they shared one module: the guard is on the route,
# so webui/route_audit.py sees it where it looks for it.
router = APIRouter(route_class=FormRoute)


#: One edit of the pre-check's report at a time. Each reads the report the job
#: holds, changes it, and hands it back (PipelineJobRunner.revise_result), and
#: much of the change is made in place, so two at once each undid part of the
#: other. They came two at once from one box: Enter fires its change and its
#: submit, and htmx gives up waiting for the first, which the server goes on
#: to answer (found by the browser test). Each holds it for milliseconds.
_REPORT_EDITS = threading.Lock()


def _one_edit_at_a_time(route):
    """The route, run under _REPORT_EDITS. FastAPI reads the route's own
    parameters through functools.wraps."""

    @functools.wraps(route)
    def edit(*args, **kwargs):
        with _REPORT_EDITS:
            return route(*args, **kwargs)

    return edit


def _precheck_report_html(
    config: Config,
    job,
    csrf_token: str,
    refused: RefusedName | None,
    pack_set_refused: RefusedName | None = None,
    pack_set_rename_error: str = "",
    tag_errors: dict[str, str] | None = None,
    tag_vocabulary: Sequence[str] = (),
    category_vocabulary: Sequence[str] = (),
    deletions: DownloadDeletions | None = None,
) -> str | None:
    """The pre-check report, re-rendered with editable names, or None
    when the panel should just show whatever the job left in `summary`
    (a run report, or a pre-check whose report is somehow gone).

    The warnings are recomputed here rather than stored with the report,
    because two of the three are questions about the filesystem and the
    answer can change between the pre-check and this page load - a pack
    landing in _UNSORTED from another window is enough."""
    if job is None or job.action != "precheck" or job.status != "succeeded":
        return None
    if not isinstance(job.payload, DryRunReport):
        return None
    html = render_dry_run_html(
        job.payload,
        editable=True,
        csrf_token=csrf_token,
        refused=refused,
        warnings=_name_warnings(job.payload),
        pack_set_refused=pack_set_refused,
        pack_set_rename_error=pack_set_rename_error,
        tag_errors=tag_errors,
        tag_vocabulary=tag_vocabulary,
        category_vocabulary=category_vocabulary,
        # Read per request, like the warnings: a choice changes the line
        # under its box at once, and the report itself only at the next
        # scan (see set_cover_of).
        cover_choices=cover_choices.load(config.config_path),
        # What Delete now has made of each download so far, read per
        # request for the same reason.
        deletion_states=deletions.states_for(job.payload.generated_at) if deletions is not None else None,
    )
    # In an element of its own, which an edit that moves a row between the
    # report's sections draws again whole (_whole_report). It hands every
    # request from inside it the number of moves it was drawn after
    # (hx-headers is inherited), so the server can tell a page that missed
    # one (_page_is_behind).
    moves = html_lib.escape(json.dumps({REPORT_MOVES_HEADER: str(job.payload.rows_moved)}))
    return f'<div id="{PRECHECK_REPORT_ID}" hx-headers="{moves}">{html}</div>'


def line_summary_html(job) -> str:
    """The Summary behind the (i) on a tab's line, as a table: Prepare's,
    drawn from its report as it is now, since an edit changes its counts,
    and a run's. Nothing while the job runs, nor for a stopped Prepare,
    which keeps no report, nor for a tidy-up, which says what it did
    under its line."""
    if job is None or job.status == "running":
        return ""
    if job.action == "precheck" and job.status == "succeeded" and isinstance(job.payload, DryRunReport):
        return render_dry_run_summary_html(job.payload)
    if job.action == "run" and isinstance(job.payload, RunReport):
        return render_run_summary_html(job.payload)
    return ""


def line_notes_html(job) -> str:
    """The kinds of download behind Notes on the Prepare tab's line, or
    nothing."""
    if job is None or job.action != "precheck" or job.status != "succeeded":
        return ""
    return render_dry_run_notes_html(job.payload) if isinstance(job.payload, DryRunReport) else ""


# --- pre-check: naming a pack before it becomes a folder ---
#
# The pre-check is where a person first sees what a pack is going to be
# called, next to the archive it came from and the notes saying what the
# naming chain stripped to get there. Before this, disagreeing with that
# name meant remembering it, running anyway, finding the pack in the
# browser and renaming the folder afterwards - three steps and a memory
# test, for a decision that was already on screen.
#
# Editing here is a string in a file (planning/name_overrides.py). The
# same edit after a run is a folder move plus a database row update in
# one operation (execution/renaming.py), which is a real risk this
# avoids entirely by being early.


def _no_precheck_html() -> str:
    """Swapped in when the edit arrives without a pre-check behind it -
    the server restarted, or a Run replaced the pre-check in the job
    slot. Returned as an ordinary 200 because htmx does not swap a 4xx,
    and a silently ignored edit is the worse failure.

    Cell-shaped, like every other answer this route gives, so it lands in
    the box that was typed into rather than replacing the table around
    it."""
    return (
        '<div class="name-cell-wrap"><p class="name-cell-error" role="alert">'
        "Prepare's list is gone. Press Prepare again to edit names."
        "</p></div>"
    )


def _planned_unit(job, unit_id: str) -> IntakeUnitPlan | None:
    """The unit a URL names, out of the pre-check still in the job slot.

    The report is the whole index: a URL carries a unit_id and nothing
    else, so a path only ever comes from what the scan itself found. The
    slot holds one job, so a Run - or a restart - takes the pre-check
    away and every picture on a stale page stops answering, which is the
    same thing that happens to the name boxes on it."""
    if job is None or job.action != "precheck" or job.status != "succeeded":
        return None
    if not isinstance(job.payload, DryRunReport):
        return None
    for up in job.payload.unit_plans:
        if up.unit.unit_id == unit_id:
            return up
    return None


@router.get("/admin/import/precheck/held")
def precheck_held(
    shown: str = Query("", alias="id"),
    session=Depends(require_admin),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
):
    """Whether the server still holds the pre-check a page was drawn from
    (render.precheck_id) - so the page can say so when it does not,
    rather than every picture and box on it failing one by one (asked,
    after an unattended update restarted the server under an open
    pre-check).

    Asked by base.html when the tab comes back into view, when a picture
    on it will not load, and every 30 seconds while it is open. One small
    answer, and no filesystem: the job slot is in memory."""
    job = jobs.current
    held = (
        job is not None
        and job.action == "precheck"
        and job.status == "succeeded"
        and isinstance(job.payload, DryRunReport)
        and precheck_id(job.payload) == shown
    )
    return JSONResponse({"held": held}, headers={"Cache-Control": "no-store"})


#: What the cover route says when it has no picture to send, as the
#: sentence the hover panel shows (base.html reads `detail`). "Press
#: Pre-check" only where pressing it is the answer: a pre-check the
#: server no longer holds, or a file that has left stl_dl. A picture that
#: cannot be drawn says why, and says a new pre-check will not help, as
#: with a "corrupted" `.jpg` that is an MP4.
COVER_PRECHECK_GONE = "The server no longer has what Prepare found. Press Prepare to continue."
COVER_GONE_FROM_STL_DL = "This picture is no longer in the download folder. Press Prepare to refresh the list."


@router.get("/admin/import/units/{unit_id}/cover")
def planned_unit_cover(
    unit_id: str,
    request: Request,
    # "full" is the hover panel's size, asked for only once a pointer has
    # rested on a row for a second (base.html). Anything else is the
    # row's own size, so a hand-typed value degrades to the cheap render.
    size: str = "thumb",
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
):
    """The picture that arrived with one planned download, downsampled
    on the fly and never stored.

    Nothing has been accepted yet, so there is no pack, no cover row and
    no thumbnail blob to serve this from - the file is still sitting in
    stl_dl beside its archive. It is READ there and nothing else: the
    pre-check does not move, rename or touch a single byte of the
    download folder, and neither does this.

    Serving the original instead would be simpler and wrong, for the
    reason the cover picker gives: the largest image measured in the
    real library is 42 MB, and a batch is dozens of rows. **The size is
    part of the validator**, or the browser answers the hover's request
    out of cache with the 256 px copy it already holds for the row.

    A unit whose picture arrived as a VIDEO gets a frame out of it
    instead, which is the same thing its pack would use as a cover once
    it exists. That one is decoded rather than opened, so it is kept in
    memory for as long as the pre-check is - see
    webui/precheck_posters.py. An image beats a video when a unit has
    both, exactly as it does on the row: the still is what the archive's
    own picture is.

    **Which of those a file IS was read from its bytes, in the
    scanner**. This does not ask again: the answer is which list the
    sidecar came out of, and a second opinion here could disagree with
    the one the pre-check's own notes were written from. The case that
    made it matter is a vendor serving an MP4 named `.gif` - routed as
    an image, Pillow could not open it and this answered 404.

    **The FIRST picture, when several arrived**. The rest are in the
    report and travel into the pack; the hover panel is not a gallery.

    **A refusal is a sentence for the operator**: the hover panel shows
    `detail` when the picture will not load. 404 is for what a new
    pre-check fixes, 422 for a file that is there and cannot be drawn.
    """
    up = _planned_unit(jobs.current, unit_id)
    if up is None:
        raise HTTPException(status_code=404, detail=COVER_PRECHECK_GONE)
    source = picture_of(up)
    if source is None:
        raise HTTPException(status_code=404, detail="No picture arrived with this download.")
    if up.unit.cover_images or up.unit.cover_videos:
        # Which list it came out of, not which extension it wears: the
        # scanner has already read the file's own bytes to decide
        # (discovery/scanner.py's _sidecar_kinds), and asking again here
        # would be a second answer that could disagree with the first.
        is_video = not up.unit.cover_images
    else:
        # A lone picture or clip, which IS its row's picture, or a loose
        # model's own picture. Neither carries a sidecar list, so its
        # kind is read here
        # - by the scanner's own rule for one file, so it is the same
        # answer the scan would have given beside an archive.
        is_video = sidecar_kind(source) == "video"
    try:
        # Belt and braces: this path came from a scan of stl_dl rather
        # than from the request, and saying so in code is what keeps it
        # true if a future caller ever hands one in.
        chosen = ensure_within(
            source.path,
            config.stl_dl_path,
            action="read",
            root_label="the download folder",
        )
        stat_result = chosen.stat()
    except (RuntimeError, OSError):
        raise HTTPException(status_code=404, detail=COVER_GONE_FROM_STL_DL) from None

    size_px = PREVIEW_SIZE_PX if size == "full" else THUMBNAIL_SIZE_PX
    other_px = THUMBNAIL_SIZE_PX if size_px == PREVIEW_SIZE_PX else PREVIEW_SIZE_PX
    etag = f'"{stat_result.st_mtime_ns}-{stat_result.st_size}-{size_px}"'
    if client_already_has(request, etag):
        return not_modified(etag)
    if is_video:
        # A frame of the clip, decoded once and held in memory for both
        # sizes (webui/precheck_posters.py): nothing may be written into
        # the download folder, so there is nowhere on disk to put it.
        data = precheck_posters.poster_jpeg(
            chosen, stat_result.st_mtime_ns, stat_result.st_size, size_px, other_px
        )
        if data is None:
            raise HTTPException(
                status_code=422,
                detail="This clip could not be decoded, so there is no frame of it to show. "
                "Pressing Prepare again will not change that.",
            )
        return Response(content=data, media_type="image/jpeg", headers=cache_headers(etag))
    if size_px == PREVIEW_SIZE_PX and file_kind.sniff(chosen, conclusive_only=True) == "GIF image":
        # A GIF is the one still format that MOVES, and the hover panel
        # is an <img>, so the original bytes animate in it for free -
        # where render_cover_thumbnail would hand back the first frame as
        # a JPEG and lose the animation that is the whole point of the
        # format. The library side has always worked this way: a pack's
        # `/packs/{id}/cover/full` is a FileResponse straight off disk.
        #
        # The FULL size only. The row's 256 px copy stays a rendered
        # JPEG, because a page of animated originals is the bandwidth
        # this route's own docstring exists to refuse - the largest image
        # measured in the real library is 42 MB and a batch is dozens of
        # rows. One plays when a pointer rests on it; the grid does not.
        try:
            return Response(
                content=chosen.read_bytes(),
                media_type="image/gif",
                headers=cache_headers(etag),
            )
        except OSError:
            raise HTTPException(status_code=404, detail=COVER_GONE_FROM_STL_DL) from None
    render = covers.render_cover_thumbnail(chosen, size_px)
    if render.image is None:
        raise HTTPException(
            status_code=422,
            detail=f"This picture cannot be shown: {render.describe()}. "
            "Pressing Prepare again will not change that.",
        )
    return Response(content=render.image, media_type="image/jpeg", headers=cache_headers(etag))


def _name_warnings(report: DryRunReport) -> dict[str, str]:
    """unit_id -> what is already spoken for about the name that unit is
    heading for, in the words shown under the box.

    A warning, not a refusal, and that is the decision: typing a name is
    deliberate, so the name is stored either way and the run is what acts
    on it - it skips the unit and says why, exactly as it does for a
    clash the naming chain produced on its own. Refusing instead threw
    away a name the person meant to type, leaving them to retype it after
    clearing the clash.

    The batch half is find_duplicate_destinations, the same function the
    pre-check marks units with, so the warning here and the skip there
    cannot drift apart or disagree about which of the two units keeps the
    name (the first in scan order does).

    The filesystem question is asked only of a hand-set name: every other
    planned unit had it asked at scan time, by planning/collision.py, and
    answered no. That matters at the scale this is aimed at - a stat call
    per unit per page render, over NFS, for a batch of thousands. The top
    of stl_tmp is not asked about: a run extracts into a folder of its
    own there, where no other name is in the way."""
    warnings: dict[str, str] = {}
    several = library_column(report.libraries)
    for unit_id, first in find_duplicate_destinations(report.unit_plans, set_of=merging_set_of).items():
        warnings[unit_id] = f"“{first}” in this list is going to this folder too, so the run will skip this one"
    # Two archives of one pack set are two folders of its pack: the run
    # numbers the later one.
    names = {up.unit.unit_id: up.unit.display_name for up in report.unit_plans}
    for unit_id, (_given, holder) in number_set_members_apart(report.unit_plans, merging_set_of).items():
        warnings[unit_id] = (
            f"“{names[holder]}” in this pack set has this name too, so the run gives one of them a number"
        )
    for up in report.unit_plans:
        if up.outcome is not UnitOutcome.PLANNED or up.destination is None or up.adds_to is not None:
            continue
        if up.unit.unit_id in warnings:
            continue
        # A CHOSEN CATEGORY moves the destination as surely as a typed
        # name does, and so does a chosen library; the scan-time check
        # asked about the folder the unit was heading for when the
        # pre-check ran - so every kind of choice gets the filesystem
        # asked again here. A unit nobody has touched is still covered by
        # the scan's own answer.
        chosen_category = up.destination.category != UNSORTED_CATEGORY_NAME
        chosen_library = up.library is not None and up.library.chosen
        if not up.destination.hand_set and not chosen_category and not chosen_library:
            continue
        name = up.destination.stl_tmp_folder_name
        if up.destination.stl_out_path is not None and up.destination.stl_out_path.exists():
            # Which library, once there is a choice of them: the same
            # category can be in two.
            where = f" in “{up.library.label}”" if several and up.library is not None else ""
            warnings[up.unit.unit_id] = (
                f"“{name}” is already a pack in {up.destination.category}{where}, "
                "so the run will skip this item"
            )
    return warnings


def merging_set_of(up: IntakeUnitPlan) -> str:
    """The pack set a unit's archive merges in, empty when none."""
    return up.pack_set if up.set_merges else ""


def _batch_holder(report: DryRunReport, plan: IntakeUnitPlan, destination) -> IntakeUnitPlan | None:
    """The other download of this pre-check already going to
    `destination`'s folder, if one is - an archive of `plan`'s own pack set
    never, since the run numbers those apart."""
    key = folder_key(destination)
    mine = merging_set_of(plan)
    for up in report.unit_plans:
        if up.unit.unit_id == plan.unit.unit_id or not makes_a_folder(up) or folder_key(up.destination) != key:
            continue
        if mine and merging_set_of(up) == mine:
            continue
        return up
    return None


def _free_the_duplicates(unit_plans: list[IntakeUnitPlan]) -> tuple[list[IntakeUnitPlan], list[IntakeUnitPlan]]:
    """Every row held because another download had its name, planned again
    once no download in the pre-check is going to that folder: (the plans,
    the rows freed). In scan order, so of two waiting on one name the
    first is freed and the second still waits.

    Without it, renaming the download that had the name would leave the
    other one saying it needed another name until the next pre-check."""
    taken = {folder_key(up.destination) for up in unit_plans if makes_a_folder(up)}
    revised: list[IntakeUnitPlan] = []
    freed: list[IntakeUnitPlan] = []
    for up in unit_plans:
        if (
            NeedsAttentionReason.DUPLICATE_NAME_IN_BATCH in up.needs_attention_reasons
            and up.destination is not None
            and up.adds_to is None
            and folder_key(up.destination) not in taken
        ):
            reasons = [r for r in up.needs_attention_reasons if r is not NeedsAttentionReason.DUPLICATE_NAME_IN_BATCH]
            up = dataclasses_replace(
                up,
                needs_attention_reasons=reasons,
                notes=[note for note in up.notes if not note.endswith(DUPLICATE_NOTE_END)],
                outcome=UnitOutcome.NEEDS_ATTENTION if reasons else UnitOutcome.PLANNED,
            )
            taken.add(folder_key(up.destination))
            freed.append(up)
        revised.append(up)
    return revised, freed


def _replan(report: DryRunReport) -> tuple[DryRunReport, bool]:
    """The report with every pack set's hold and cover planned again,
    both ways (planning/dryrun.replan_pack_sets), its counts redone, and
    whether any row changed sections: a set that became ready, or
    stopped being ready. A move is counted on the report (`rows_moved`).

    After an edit that can change a set: what is in it (its box, its
    name) or whether a member still blocks it (a name, an overlap's
    choice). The run plans afresh either way; this is so the page says
    what it will do."""
    before = {up.unit.unit_id: up.outcome for up in report.unit_plans}
    replan_pack_sets(report.unit_plans, report.pack_sets)
    moved = any(before.get(up.unit.unit_id) is not up.outcome for up in report.unit_plans)
    return (
        dataclasses_replace(
            report,
            summary=summarize(report.unit_plans),
            rows_moved=report.rows_moved + 1 if moved else report.rows_moved,
        ),
        moved,
    )


#: The element the pre-check's report is drawn in, which an edit that
#: moves a row between its sections draws again whole.
PRECHECK_REPORT_ID = "precheck-report"
#: The header every request from inside that element carries: how many
#: moves the page was drawn after (DryRunReport.rows_moved).
REPORT_MOVES_HEADER = "X-Report-Moves"


def _page_is_behind(request: Request, report: DryRunReport, moved: bool) -> bool:
    """Whether the page this edit came from shows rows where they no
    longer are, so that only the whole report answers it.

    Not only when this edit moved one. Enter in a box fires its change
    and its submit, and htmx keeps the answer to the second: the first
    moved the row, the second moved nothing, and a page answered with
    only its cell kept the row where it was (found by the browser test).
    Two tabs do the same. A request without the header, a form posted
    with no script, has only this edit to go by."""
    drawn = request.headers.get(REPORT_MOVES_HEADER)
    if drawn is None:
        return moved
    return drawn != str(report.rows_moved)


def _whole_report(
    request: Request, config: Config, jobs: PipelineJobRunner, conn: sqlite3.Connection, deletions: DownloadDeletions
) -> HTMLResponse:
    """The whole report, drawn again in place of the one on the page,
    whatever element the edit's form aimed at (HX-Retarget).

    For an edit that moved a row between Attention required and Packs:
    swapping cells cannot move a row from one table to another, and a
    page that keeps it where it was says the opposite of what the run
    will do."""
    html = _precheck_report_html(
        config,
        jobs.current,
        csrf_token_for(request),
        None,
        tag_vocabulary=library_db.tag_names(conn),
        category_vocabulary=library_db.list_categories(conn),
        deletions=deletions,
    )
    # The counts behind the (i) on the Prepare tab's line change with the
    # move: drawn again, out of band.
    summary = line_summary_html(jobs.current)
    if html and summary:
        html += import_tabs.summary_tooltip("prepare", summary, oob=True)
    return HTMLResponse(
        html or "", headers={"HX-Retarget": f"#{PRECHECK_REPORT_ID}", "HX-Reswap": "outerHTML"}
    )


def _accept_unit_name(config: Config, plan: IntakeUnitPlan, typed: str, automatic: str) -> str | None:
    """Store, or drop, this unit's override; return what is now in force
    (None meaning the automatic name). Raises NameRefused with text to
    show the person who typed it.

    The only thing refused here is a name the library could not make a
    folder out of at all - a slash, a dot-prefix, a reserved name. A name
    that is merely already taken is stored like any other and warned
    about (_name_warnings); it is not the pre-check's business to decide
    a person mistyped."""
    unit_id = plan.unit.unit_id
    if not typed.strip():
        name_overrides.clear(config.config_path, unit_id)
        return None
    cleaned = name_overrides.clean(typed)
    if cleaned == automatic:
        # Typing the name the chain already produced is agreement, not an
        # override. Storing it would outlive the reason for it: a later
        # marketing-string addition would then be silently overruled by a
        # decision nobody remembers making.
        name_overrides.clear(config.config_path, unit_id)
        return None
    name_overrides.set_name(
        config.config_path, unit_id=unit_id, name=cleaned, source_name=plan.unit.display_name
    )
    return cleaned


def _library_root(report: DryRunReport, plan: IntakeUnitPlan) -> Path:
    """The library a unit's pack goes into, as the pre-check resolved it
    (planning/library_choice.py). A name or a category typed later moves
    the folder inside it, never out of it."""
    if plan.library is not None:
        return plan.library.path
    return report.libraries.default.path


def _refuse_a_name_still_taken(
    config: Config, report: DryRunReport, root: Path, plan: IntakeUnitPlan, typed: str, marketing_db, category
) -> None:
    """Raise NameRefused when `typed` would land on a pack that exists, or
    on the folder another download of this pre-check is going to.

    Only for a row held by its name, where it is the whole point: the row
    is there because its name is taken, and a new name that is taken too
    fixes nothing. A planned row keeps the other rule - stored and warned
    about - because there a typed name is a decision about a folder that
    does not exist yet, and _name_warnings says what is in its way."""
    cleaned = name_overrides.clean(typed)
    candidate, _ = resolve_destination(
        plan.unit, root, marketing_db, override=cleaned, category=category
    )
    if candidate.stl_out_path is not None and candidate.stl_out_path.exists():
        raise name_overrides.NameRefused(
            f"“{candidate.stl_tmp_folder_name}” is a pack in {candidate.category} too. Choose a name no pack has"
        )
    holder = _batch_holder(report, plan, candidate)
    if holder is not None:
        raise name_overrides.NameRefused(
            f"“{holder.unit.display_name}” in this list is going to “{candidate.stl_tmp_folder_name}” too. "
            "Choose a name no other download has"
        )


def _renamed_clash(
    conn: sqlite3.Connection,
    report: DryRunReport,
    plan: IntakeUnitPlan,
    destination,
    previous_notes: list[str],
    dest_notes: list[str],
) -> IntakeUnitPlan:
    """A row held by its name, under its new one: the notes about the pack
    or the download that had the old name go, the download is compared
    again with the packs of the new one (content_verdict.judge - cached,
    so a lookup and no read), and it is planned if the name was all that
    held it."""
    old = set(previous_notes)
    old.add(what_is_on_the_name(conn, plan.destination.stl_out_path))
    if plan.content_verdict is not None:
        old.update(content_verdict.describe(plan.content_verdict, plan.destination))
    verdict = content_verdict.judge(plan.unit, destination, conn) if plan.content_verdict is not None else None
    notes = [note for note in plan.notes if note not in old and not note.endswith(DUPLICATE_NOTE_END)] + dest_notes
    if verdict is not None:
        notes += content_verdict.describe(verdict, destination)
    reasons = [r for r in plan.needs_attention_reasons if r not in SETTLED_BY_A_NAME]
    if destination.stl_out_path is not None and destination.stl_out_path.exists():
        # Only after ↺, which puts back the automatic name - the taken one.
        reasons.append(NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT)
        if verdict is None:
            notes.append(what_is_on_the_name(conn, destination.stl_out_path))
    holder = _batch_holder(report, plan, destination)
    if holder is not None:
        # The same, for a name another download of this pre-check has.
        reasons.append(NeedsAttentionReason.DUPLICATE_NAME_IN_BATCH)
        notes.append(duplicate_note(holder.unit.display_name, destination.stl_tmp_folder_name))
    return dataclasses_replace(
        plan,
        destination=destination,
        needs_attention_reasons=reasons,
        notes=notes,
        content_verdict=verdict if verdict is not None else plan.content_verdict,
        outcome=UnitOutcome.NEEDS_ATTENTION if reasons else UnitOutcome.PLANNED,
    )


@router.post("/admin/import/units/{unit_id}/name")
@_one_edit_at_a_time
def set_planned_unit_name(
    unit_id: str,
    request: Request,
    new_name: str = Form(""),
    reset: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
    deletions: DownloadDeletions = Depends(get_download_deletions),
) -> Response:
    """Set (or clear) the name one unit will land under: a planned unit,
    or one in Attention required because its name is taken, by a pack or
    by another download of this pre-check, and nothing else there - no
    other needs-attention row is fixed by a name.

    A name is also a statement about the rows around it, as a pack set
    is: the download that had the name gives it up, and one held for want
    of it is planned again (_free_the_duplicates), with every set line
    that changed, out of band.

    Answers in whichever shape the caller can use: htmx gets back exactly
    the cell it edited (report/render.py's name_cell_id - anything wider
    would re-render the boxes beside it and throw away names typed into
    them but not yet left, which is the bug this shape exists to fix),
    and a plain form POST gets a redirect, the refusal left for the page
    it lands on (webui/notices.py)."""
    htmx = bool(request.headers.get("hx-request"))
    job = jobs.current
    report = job.payload if job is not None and job.action == "precheck" else None
    plan = None
    if isinstance(report, DryRunReport):
        plan = next((up for up in report.unit_plans if up.unit.unit_id == unit_id), None)
    clash = plan is not None and held_by_its_name(plan)
    if plan is None or (plan.outcome is not UnitOutcome.PLANNED and not clash):
        if htmx:
            return HTMLResponse(_no_precheck_html())
        return RedirectResponse("/admin/import", status_code=303)

    typed = "" if reset else new_name
    marketing_db = load_with_override(config.config_path)
    previous = name_overrides.load(config.config_path).get(unit_id)
    # Renaming must not move a pack out of the category it was filed in:
    # both resolutions below carry the category the plan already has.
    category = plan.destination.category if plan.destination else None
    # And not out of its library either.
    root = _library_root(report, plan)
    automatic, previous_notes = resolve_destination(
        plan.unit,
        root,
        marketing_db,
        override=previous,
        category=category,
    )
    try:
        if clash and typed.strip():
            _refuse_a_name_still_taken(config, report, root, plan, typed, marketing_db, category)
        chosen = _accept_unit_name(config, plan, typed, automatic.stl_tmp_folder_name)
    except name_overrides.NameRefused as exc:
        refused = RefusedName(unit_id=unit_id, attempted=typed, message=str(exc))
        if htmx:
            return HTMLResponse(render_name_cell(plan, csrf_token=csrf_token_for(request), refused=refused))
        return notices.redirect(
            request, "/admin/import", rename_unit=unit_id, rename_error=str(exc), rename_typed=typed
        )

    destination, dest_notes = resolve_destination(
        plan.unit,
        root,
        marketing_db,
        override=chosen,
        category=category,
    )
    if clash:
        updated = _renamed_clash(conn, report, plan, destination, previous_notes, dest_notes)
    else:
        # Only the destination's own notes change. The rest of this unit's
        # notes were produced by things a name cannot affect - the cover
        # image and video it carries, a duplicate pair it verified, a
        # multipart set missing its tail - and re-running those to rebuild
        # the list would mean re-hashing the archive. resolve_destination is
        # pure, so asking it what it said last time is exact.
        kept = [note for note in plan.notes if note not in previous_notes]
        # Everything else the plan carries stays as it was - its pack set,
        # its tags, what it has in common with the library.
        updated = dataclasses_replace(
            plan,
            destination=destination,
            needs_attention_reasons=list(plan.needs_attention_reasons),
            notes=kept + dest_notes,
        )
    notes_before = pack_set_notes(report)
    unit_plans = [updated if up is plan else up for up in report.unit_plans]
    # The name this unit had may be the one another was held for.
    unit_plans, freed = _free_the_duplicates(unit_plans)
    revised = _redescribe(config, dataclasses_replace(report, unit_plans=unit_plans))
    # A name freed may be what a set was waiting for. summary and
    # payload move together: the summary is the fallback the panel shows
    # if the report is ever gone, and one describing names the other no
    # longer holds is exactly the drift the pairing prevents. The counts
    # are redone because a clash renamed free moves a row.
    revised, set_moved = _replan(revised)
    jobs.revise_result(summary=render_dry_run_html(revised), payload=revised)
    if not htmx:
        return RedirectResponse("/admin/import", status_code=303)
    # A set this name made ready, or stopped, moves its downloads between
    # Attention required and Packs: the whole report.
    if _page_is_behind(request, revised, set_moved):
        return _whole_report(request, config, jobs, conn, deletions)
    # The revised report, not the one this request started with: a clash
    # is a question about where every OTHER unit is now heading, and this
    # unit's own new name is half the answer.
    token = csrf_token_for(request)
    final = {up.unit.unit_id: up for up in revised.unit_plans}
    updated = final[unit_id]
    ready = {set_plan.name for set_plan in revised.pack_sets if set_plan.ready}
    said = []
    if clash and (updated.outcome is UnitOutcome.PLANNED or updated.pack_set in ready):
        said.append(_free_now(updated, ready))
    for up in freed:
        if up.unit.unit_id != unit_id:
            said.append(f"{up.unit.display_name} can be “{up.destination.stl_tmp_folder_name}” now.")
    cells = "".join(
        render_name_cell(
            final[up.unit.unit_id],
            csrf_token=token,
            status=_free_now(final[up.unit.unit_id], ready, given_up=True),
            oob=True,
        )
        for up in freed
        if up.unit.unit_id != unit_id
    )
    changed = _cells_whose_note_changed(revised, notes_before, edited="", csrf_token=token)
    if changed:
        changed += render_pack_sets_html(revised, editable=True, csrf_token=token, oob=True)
    return HTMLResponse(
        render_name_cell(
            updated,
            csrf_token=token,
            warning=_name_warnings(revised).get(unit_id, ""),
            status=" ".join(said),
        )
        + cells
        + changed
    )


def _free_now(up: IntakeUnitPlan, ready: set[str], *, given_up: bool = False) -> str:
    """What a row whose name is free now says under its box: the row just
    renamed, or, `given_up`, one another download's new name freed."""
    first = "No other download is going to this name now" if given_up else "No pack has this name"
    if up.pack_set in ready:
        return f"{first}, and the pack set “{up.pack_set}” can go ahead."
    return f"{first}, so the run makes it a pack under it."


# --- pre-check: saying several archives are one pack ---
#
# The other half of naming a pack before it exists (planning/pack_sets.py).
# The Renamed box answers "what will this archive be called"; the Pack set
# box answers "is this archive one of several that make one pack", which
# used to be answerable only afterwards, by finding the packs in the
# library and merging them - and at 150 archives that means remembering
# which downloads belonged together.


def _no_precheck_pack_set_html() -> str:
    """The same answer _no_precheck_html gives, in the shape of a Pack set
    cell rather than a Renamed one."""
    return (
        '<div class="name-cell-wrap"><p class="name-cell-error" role="alert">'
        "Prepare's list is gone. Press Prepare again to edit pack sets."
        "</p></div>"
    )


def _cells_whose_note_changed(
    report: DryRunReport, before: dict[str, str], *, edited: str, csrf_token: str
) -> str:
    """Out-of-band cells for every OTHER row this edit changed the meaning
    of.

    A pack set is a statement about the rows around it, and the line under
    each box says what that row is waiting for - so joining a set silently
    invalidates the note on every archive already in it. The edited cell
    comes back as the response itself; these are its neighbours, and
    without them the first archive in a set goes on saying "held - the
    only archive in this set" while three more sit under it (reported,
    with a screenshot of exactly that).

    Diffed rather than "every member of the affected set": the note is
    the thing on screen, so what changed it is the right question, and
    it catches the cases a membership list would miss - the archive left
    alone in the set this one just left, and a destination warning that
    appears or clears.
    """
    after = pack_set_notes(report)
    return "".join(
        render_pack_set_cell(
            up, csrf_token=csrf_token, note=after.get(up.unit.unit_id, ""), oob=True
        )
        for up in report.unit_plans
        if up.unit.unit_id != edited
        and after.get(up.unit.unit_id, "") != before.get(up.unit.unit_id, "")
    )


def _refuse_a_unit_no_set_can_use(plan) -> None:
    """Stop a file that can never leave the set from entering it.

    Raised as SetNameRefused so it renders in the red cell the box
    already has for a bad name - the operator is looking at exactly one
    place when they type, and that is where a refusal belongs. The
    alternative, storing it and reporting the hold, is what produced a
    set that could never be built and said only that it was waiting.
    """
    if pack_sets.member_role(plan.unit) is None:
        raise pack_sets.SetNameRefused(
            "only an archive or a cover image can be in a pack set, and this is neither"
        )


def _redescribe(config: Config, report: DryRunReport) -> DryRunReport:
    """Recompute the report's pack sets from the file, in place.

    describe_pack_sets and nothing else: the hold it comes with in a scan
    is applied again by _replan, in the routes whose edit can change it
    (a set's box or name, a name freed). It used to be applied by none,
    so that rows would not move under a reader typing, and the page then
    said a set of one was held while its Pack sets row said it was ready.
    """
    sets = pack_sets.as_scanned(pack_sets.load(config.config_path), [up.unit for up in report.unit_plans])
    report.pack_sets = describe_pack_sets(
        report.unit_plans, sets, report.libraries, library_choice.chosen(config.config_path, report.libraries)
    )
    return report


def _refile_members_whose_set_changed(
    config: Config, report: DryRunReport, merged_before: dict[str, bool], *, csrf_token: str
) -> str:
    """Re-resolve the destination of every planned unit whose set started
    or stopped merging with this edit, and answer with their Category
    and Tags cells, out of band.

    An archive is filed and tagged with its set only once the set merges,
    and that is a fact about the OTHER archives in it: the second archive
    typed into a set moves the first one's boxes to the set's row, and
    the one that leaves a set of two gives the other its own boxes back.
    Without this the row whose box was not touched would go on showing,
    and the report go on planning, where it was headed before.
    """
    cells = []
    for up in report.unit_plans:
        if merged_before.get(up.unit.unit_id, False) == up.set_merges:
            continue
        # A download held only by its set is re-filed too: the hold comes
        # and goes with the set, and the destination it is held with is
        # the one it goes to once the set lets it.
        held_by_its_set = up.needs_attention_reasons == [NeedsAttentionReason.PACK_SET_INCOMPLETE]
        if up.destination is None or not (up.outcome is UnitOutcome.PLANNED or held_by_its_set):
            continue
        _refile(config, report, up)
        if up.outcome is not UnitOutcome.PLANNED:
            continue
        cells.append(render_category_cell(up, csrf_token=csrf_token, oob=True))
        cells.append(_library_cell_oob(report, up, csrf_token))
        cells.append(render_technology_cell(up, csrf_token=csrf_token, oob=True))
        cells.append(render_tags_cell(up, csrf_token=csrf_token, oob=True))
    return "".join(cells)


def _library_cell_oob(report: DryRunReport, plan: IntakeUnitPlan, csrf_token: str) -> str:
    """The row's Library cell out of band, when the page has the column:
    whatever re-files a row can change whether its library is a choice."""
    if not library_column(report.libraries):
        return ""
    return render_library_cell(plan, libraries=report.libraries, csrf_token=csrf_token, oob=True)


def _refile_set_members(config: Config, report: DryRunReport, name: str) -> None:
    """Re-resolve every archive of the set `name` after its category or
    library changed: they are extracted into the library its pack is
    built in. Their cells say "with its pack set", so none is redrawn."""
    for up in report.unit_plans:
        if up.pack_set == name and up.set_merges and up.destination is not None:
            _refile(config, report, up)


@router.post("/admin/import/units/{unit_id}/pack-set")
@_one_edit_at_a_time
def set_unit_pack_set(
    unit_id: str,
    request: Request,
    pack_set: str = Form(""),
    reset: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
    conn: sqlite3.Connection = Depends(get_db),
    deletions: DownloadDeletions = Depends(get_download_deletions),
) -> Response:
    """Put one archive into a pack set, or take it out of one.

    Answers with its own cell AND, out of band, the whole sets section -
    which is where this differs from the Renamed box. A name is a
    statement about one unit; a pack set is a statement about the others
    too, since the second archive to join one is what stops the first
    being held for want of company. When that moves a row between
    Attention required and Packs, the answer is the whole report
    (_whole_report).
    """
    htmx = bool(request.headers.get("hx-request"))
    job = jobs.current
    report = job.payload if job is not None and job.action == "precheck" else None
    plan = None
    if isinstance(report, DryRunReport):
        plan = next((up for up in report.unit_plans if up.unit.unit_id == unit_id), None)
    if plan is None:
        if htmx:
            return HTMLResponse(_no_precheck_pack_set_html())
        return RedirectResponse("/admin/import", status_code=303)

    # Read before anything changes: the response has to carry back every
    # OTHER row whose note, or whose category, this edit invalidates.
    notes_before = pack_set_notes(report)
    merged_before = {up.unit.unit_id: up.set_merges for up in report.unit_plans}
    typed = "" if reset else pack_set
    try:
        if typed.strip():
            _refuse_a_unit_no_set_can_use(plan)
            pack_sets.set_for(
                config.config_path,
                unit_id=unit_id,
                name=typed,
                source_name=plan.unit.display_name,
            )
        else:
            pack_sets.clear(config.config_path, unit_id)
    except pack_sets.SetNameRefused as exc:
        refused = RefusedName(unit_id=unit_id, attempted=typed, message=str(exc))
        if htmx:
            return HTMLResponse(render_pack_set_cell(plan, csrf_token=csrf_token_for(request), refused=refused))
        return notices.redirect(request, "/admin/import", set_unit=unit_id, set_error=str(exc), set_typed=typed)

    revised = _redescribe(config, report)
    # Joining or leaving a set changes the category in force for this
    # archive - a member of a set that merges files with it, in
    # _UNSORTED - and so can a second archive joining its set, for the
    # FIRST one. Every row whose set started or stopped merging is
    # re-resolved and its Category cell swapped between the box and the
    # note; this row always is. PLANNED rows only: nothing else has either
    # cell.
    token = csrf_token_for(request)
    in_the_planned_table = plan.outcome is UnitOutcome.PLANNED and plan.destination is not None
    if in_the_planned_table:
        merged_before[unit_id] = not plan.set_merges
    category_cells = _refile_members_whose_set_changed(config, revised, merged_before, csrf_token=token)
    revised, moved = _replan(revised)
    jobs.revise_result(summary=render_dry_run_html(revised), payload=revised)
    if not htmx:
        return RedirectResponse("/admin/import", status_code=303)
    if _page_is_behind(request, revised, moved):
        return _whole_report(request, config, jobs, conn, deletions)
    return HTMLResponse(
        render_pack_set_cell(
            plan,
            csrf_token=token,
            note=pack_set_notes(revised).get(unit_id, ""),
        )
        + render_pack_sets_html(revised, editable=True, csrf_token=token, oob=True)
        + _cells_whose_note_changed(revised, notes_before, edited=unit_id, csrf_token=token)
        + category_cells
    )


@router.post("/admin/import/pack-sets/rename")
@_one_edit_at_a_time
def rename_pack_set(
    request: Request,
    old_name: str = Form(...),
    new_name: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
    conn: sqlite3.Connection = Depends(get_db),
    deletions: DownloadDeletions = Depends(get_download_deletions),
) -> Response:
    """Rename a whole pack set - every member at once.

    A five-member set is otherwise five corrections, each of which can be
    mistyped the way the first one was; and renaming a set onto a name
    that already exists is how a set split by a typo gets put back
    together, so it joins rather than refuses (planning/pack_sets.rename).
    """
    htmx = bool(request.headers.get("hx-request"))
    job = jobs.current
    report = job.payload if job is not None and job.action == "precheck" else None
    if not isinstance(report, DryRunReport):
        if htmx:
            return HTMLResponse(_no_precheck_pack_set_html())
        return RedirectResponse("/admin/import", status_code=303)

    error = ""
    # Whose boxes will have to change, read BEFORE the rename: a member
    # still showing the old name would put itself back under it the next
    # time it was left, splitting the set the rename just repaired. Their
    # notes can move too, and so can the notes of a set this one is being
    # renamed INTO - which is what notes_before is for.
    moving = [up for up in report.unit_plans if up.pack_set == old_name]
    notes_before = pack_set_notes(report)
    merged_before = {up.unit.unit_id: up.set_merges for up in report.unit_plans}
    if new_name.strip() and new_name.strip() != old_name:
        try:
            pack_sets.rename(config.config_path, old_name, new_name)
        except pack_sets.SetNameRefused as exc:
            error = str(exc)
    revised = _redescribe(config, report)
    # Renaming a set onto another joins the two, which can make a set of
    # one archive merge - and file its pack in _UNSORTED.
    token = csrf_token_for(request)
    category_cells = _refile_members_whose_set_changed(config, revised, merged_before, csrf_token=token)
    # And the joined set may be built in another library than the one
    # this set was.
    for up in moving:
        if up.set_merges and up.destination is not None:
            _refile(config, revised, up)
    revised = _redescribe(config, revised)
    # Joining two sets can make one ready, and its downloads leave
    # Attention required.
    revised, moved = _replan(revised)
    jobs.revise_result(summary=render_dry_run_html(revised), payload=revised)
    if not htmx:
        return notices.redirect(request, "/admin/import", set_rename_error=error)
    if not error and _page_is_behind(request, revised, moved):
        return _whole_report(request, config, jobs, conn, deletions)
    notes = pack_set_notes(revised)
    moved = {up.unit.unit_id for up in moving}
    cells = "".join(
        render_pack_set_cell(up, csrf_token=token, note=notes.get(up.unit.unit_id, ""), oob=True)
        for up in moving
    )
    cells += "".join(
        render_pack_set_cell(up, csrf_token=token, note=notes.get(up.unit.unit_id, ""), oob=True)
        for up in revised.unit_plans
        if up.unit.unit_id not in moved
        and notes.get(up.unit.unit_id, "") != notes_before.get(up.unit.unit_id, "")
    )
    return HTMLResponse(
        render_pack_sets_html(revised, editable=True, csrf_token=token, rename_error=error)
        + cells
        + category_cells
    )


# --- pre-check: tagging a pack before it is one ---
#
# The third editable cell, and the simplest (planning/pack_tags.py). The
# Renamed box decides where a unit lands and the Pack set box decides
# what it lands WITH; this one records something about it that disk
# cannot re-derive and nobody else will ever supply.
#
# It is here rather than only on the pack page because the pack page is
# not where anybody is looking. The pre-check is the row where the
# archive's name, its picture and the folder it is about to become are
# all on screen at once.


def _no_precheck_tags_html() -> str:
    """The same answer the other two cells give, in the shape of a Tags
    cell rather than a Renamed or a Pack set one."""
    return (
        '<div class="tags-cell"><p class="name-cell-error" role="alert">'
        "Prepare's list is gone. Press Prepare again to edit tags."
        "</p></div>"
    )


def _unit_that_becomes_a_pack(job, unit_id: str) -> IntakeUnitPlan | None:
    """The unit a URL names, if it is one a tag or a category can be
    given.

    PLANNED only, of the rows, gets the Category and Tags cells: only
    the ones that will become packs. An orphan never becomes one; a unit
    that is already in the library IS one, somewhere else, and tagging
    that is a job for its own page; and a unit that is parked or still
    arriving is not going anywhere until the thing blocking it is dealt
    with. The cell is not rendered on any of them, and this is the guard
    behind that.
    """
    up = _planned_unit(job, unit_id)
    # A planned unit with no destination becomes no pack: a pack set's
    # cover, which goes into the pack its set makes. Nor does one adding
    # its files to a pack already in the library. A category or a tag
    # given to either would be stored and applied to nothing.
    # becomes_its_own_pack is the renderer's half of this rule.
    if up is None or not becomes_its_own_pack(up):
        return None
    return up


def _tags_response(
    request: Request,
    config: Config,
    jobs: PipelineJobRunner,
    plan: IntakeUnitPlan,
    error: str = "",
) -> Response:
    """This one cell, re-read from the file, or a redirect for a plain
    form POST.

    Re-read rather than patched: the file is what the run will act on,
    so rendering anything else would show a state nothing else in the
    system agrees with. It is one small JSON read per edit, against a
    file holding one entry per unit the operator has touched.

    The report in the job slot is revised too, because it is what a full
    page load re-renders from and what the run reads the tags off if the
    operator presses Run without touching the page again.
    """
    htmx = bool(request.headers.get("hx-request"))
    plan.tags = list(pack_tags.load(config.config_path).get(plan.unit.unit_id, ()))
    report = jobs.current.payload if jobs.current is not None else None
    if isinstance(report, DryRunReport):
        # summary and payload move together, the same pairing the Renamed
        # box keeps: the summary is the fallback the panel shows if the
        # report is ever gone, and one describing tags the other no
        # longer holds is exactly the drift that pairing prevents.
        jobs.revise_result(summary=render_dry_run_html(report), payload=report)
    if not htmx:
        return RedirectResponse("/admin/import", status_code=303)
    return HTMLResponse(
        render_tags_cell(plan, csrf_token=csrf_token_for(request), error=error)
    )


@router.post("/admin/import/units/{unit_id}/tags")
@_one_edit_at_a_time
def add_planned_unit_tag(
    unit_id: str,
    request: Request,
    name: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    """Give one planned unit one more tag - or several, a comma between
    them (library_db.split_typed_tags).

    An empty box is a no-op rather than a refusal: the form posts on
    submit, and submitting nothing is how a person changes their mind
    about typing. Everything else a name can be wrong about -
    unnormalisable, too long, one tag too many - comes back as a line
    under the box, where the typing happened. With several at once, the
    ones that are fine are kept and the line names the ones that were
    not.
    """
    plan = _unit_that_becomes_a_pack(jobs.current, unit_id)
    if plan is None:
        if request.headers.get("hx-request"):
            return HTMLResponse(_no_precheck_tags_html())
        return RedirectResponse("/admin/import", status_code=303)
    if plan.pack_set and plan.set_merges:
        # The page was drawn before this archive's set merged. Its tags
        # are the set's now, on the set's row - answer with the note the
        # cell should be showing rather than store what nobody can see.
        return _tags_response(request, config, jobs, plan)
    errors = []
    known = [*library_db.tag_names(conn), *plan.tags]
    for piece in library_db.split_typed_tags(name, known):
        try:
            pack_tags.add(
                config.config_path,
                unit_id=unit_id,
                name=piece,
                source_name=plan.unit.display_name,
            )
        except TagRefused as exc:
            errors.append(f"{piece}: {exc}" if piece != name.strip() else str(exc))
    return _tags_response(request, config, jobs, plan, "; ".join(errors))


@router.post("/admin/import/units/{unit_id}/tags/remove")
@_one_edit_at_a_time
def remove_planned_unit_tag(
    unit_id: str,
    request: Request,
    name: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
) -> Response:
    """Take one tag off one planned unit.

    Cannot be refused, and that is the difference from the add: the name
    came off a chip this page rendered, not out of a box. A name that
    matches nothing is simply a no-op - the operator pressed the same
    cross twice, or two windows are looking at one unit.
    """
    plan = _unit_that_becomes_a_pack(jobs.current, unit_id)
    if plan is None:
        if request.headers.get("hx-request"):
            return HTMLResponse(_no_precheck_tags_html())
        return RedirectResponse("/admin/import", status_code=303)
    if plan.pack_set and plan.set_merges:
        # See add_planned_unit_tag: the set's row is where its tags go.
        return _tags_response(request, config, jobs, plan)
    pack_tags.remove(config.config_path, unit_id, name)
    return _tags_response(request, config, jobs, plan)


# --- pre-check: the print technology a pack gets ---
#
# The Tech column, between Library and Tags. It starts on what the
# download's files say - Resin where one is a resin slicer's project or a
# name says "supported" - and the pack gets what it shows. A choice equal
# to what was found is never stored (planning/pack_technologies.py).


def _no_precheck_technology_html() -> str:
    """The answer the other cells give, in the shape of a Tech cell."""
    return (
        '<div class="name-cell-wrap technology-cell"><p class="name-cell-error" role="alert">'
        "Prepare's list is gone. Press Prepare again to choose a technology."
        "</p></div>"
    )


@router.post("/admin/import/units/{unit_id}/technology")
@_one_edit_at_a_time
def set_planned_unit_technology(
    unit_id: str,
    request: Request,
    technology: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
) -> Response:
    """Choose the print technology one planned unit's pack gets: None,
    Resin or FDM.

    Only where the row has the cell, by the Tags route's guard
    (_unit_that_becomes_a_pack). A member of a set that merges answers
    with the note its cell shows, as the Tags box does: the set's row is
    where its pack's technology is chosen. A value that is none of the
    three is refused with a 400 - the select offers nothing else.

    Answers with its own cell, re-read from the file, and revises the
    report in the job slot with it, as every cell on this page does."""
    htmx = bool(request.headers.get("hx-request"))
    plan = _unit_that_becomes_a_pack(jobs.current, unit_id)
    if plan is None:
        if htmx:
            return HTMLResponse(_no_precheck_technology_html())
        return RedirectResponse("/admin/import", status_code=303)
    token = csrf_token_for(request)
    if plan.pack_set and plan.set_merges:
        return HTMLResponse(render_technology_cell(plan, csrf_token=token))
    try:
        pack_technologies.set_for(
            config.config_path,
            unit_id=unit_id,
            technology=technology,
            found=plan.found_technology,
            source_name=plan.unit.display_name,
        )
    except pack_technologies.TechnologyRefused as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    report = jobs.current.payload
    apply_technology_choices([plan], pack_technologies.load(config.config_path))
    jobs.revise_result(summary=render_dry_run_html(report), payload=report)
    if not htmx:
        return RedirectResponse("/admin/import", status_code=303)
    return HTMLResponse(render_technology_cell(plan, csrf_token=token))


# --- pre-check: filing a pack before it is one ---
#
# The fourth editable cell (planning/pack_categories.py), between Pack set
# and Tags. A category is a PLACE, so this changes the folder the run will
# create - and doing that here, before the pack exists, is strictly easier
# than the Change category... move afterwards: no library lock, no
# rollback, no partial-failure page.


def _refile(config: Config, report: DryRunReport, plan: IntakeUnitPlan) -> None:
    """Re-resolve this plan's destination from the files as they stand
    now - its typed name, the category in force and the library that
    gives (planning/library_choice.py) - in place.

    The category in force is NONE for a member of a set that merges,
    which is extracted into `_UNSORTED` and moved into the set's own
    category by the merge that builds it (see render_category_cell), and
    the stored choice otherwise. That is why the Pack set box calls
    this too: joining or leaving a set - or a second archive joining this
    one's - changes where the archive is headed without anyone touching
    its Category box.

    Only the destination and the library move. resolve_destination's
    notes are about the NAME, which nothing here changed, so the plan's
    notes stay as they are - but for the hold a library that cannot be
    written puts on it (dryrun.give_library), which goes with the library.
    """
    if plan.destination is None:
        return
    chosen = library_choice.chosen(config.config_path, report.libraries)
    merging_set = plan.pack_set if plan.set_merges else None
    place = library_choice.place_of(report.libraries, chosen, plan.unit.unit_id, merging_set=merging_set)
    category = None if plan.set_merges else chosen.categories.get(plan.unit.unit_id)
    plan.category_note = chosen.category_notes.get(plan.unit.unit_id, "")
    plan.destination, _notes = resolve_destination(
        plan.unit,
        place.path,
        load_with_override(config.config_path),
        override=name_overrides.load(config.config_path).get(plan.unit.unit_id),
        category=category,
    )
    give_library(plan, place)


def categories_changed(
    config: Config, jobs: PipelineJobRunner, conn: sqlite3.Connection, names: Iterable[str]
) -> None:
    """Prepare's list after a rename or a merge on the Categories page
    (execution/rename_category.py, execution/merge_categories.py): each row
    and set that was filed in any of `names`, or says that its category
    was renamed, is filed again by the choices as they are now. A page that shows the list from
    before is answered whole at its next edit, as after a row that moved
    (_page_is_behind)."""
    with _REPORT_EDITS:
        job = jobs.current
        if job is None or job.action != "precheck" or not isinstance(job.payload, DryRunReport):
            return
        report = job.payload
        report.libraries = library_choice.found(conn, config)
        changed = {category_key(name) for name in names}
        for plan in report.unit_plans:
            destination = plan.destination
            if plan.set_merges or destination is None or destination.stl_out_path is None:
                continue
            if plan.category_note or category_key(destination.category) in changed:
                _refile(config, report, plan)
        for merging in [one.name for one in report.pack_sets if one.merges]:
            _refile_set_members(config, report, merging)
        revised = dataclasses_replace(_redescribe(config, report), rows_moved=report.rows_moved + 1)
        jobs.revise_result(summary=render_dry_run_html(revised), payload=revised)


@contextlib.contextmanager
def _choosing_a_category(lock: LibraryLock):
    """A category being chosen on a row, which a rename waits out, or why
    it cannot be now: the name chosen may be the one that is going."""
    blocker = lock.start_reading(_CHOOSING)
    try:
        yield None if blocker is None else lib_lock.not_while(blocker)
    finally:
        if blocker is None:
            lock.stop_reading(_CHOOSING)


_CHOOSING = "a category being chosen"


def _no_precheck_category_html() -> str:
    """The same answer the other cells give, in the shape of a Category
    cell."""
    return (
        '<div class="name-cell-wrap category-cell"><p class="name-cell-error" role="alert">'
        "Prepare's list is gone. Press Prepare again to choose categories."
        "</p></div>"
    )


@router.post("/admin/import/units/{unit_id}/category")
@_one_edit_at_a_time
def set_planned_unit_category(
    unit_id: str,
    request: Request,
    category: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
    conn: sqlite3.Connection = Depends(get_db),
    lock: LibraryLock = Depends(get_library_lock),
) -> Response:
    """Choose where one planned unit is filed.

    Answers with its own cell AND, out of band, the same row's Pack name
    cell - because the line under THAT box is where this row's
    destination warnings live, and a new category is a new destination.
    "`Dragon` is already a pack in Fantasy" is a fact about the category
    just picked, and without the swap it would not appear until the next
    page load. Swapping a box in the same row is safe in a way a
    neighbour's is not: the operator has just left THIS box, so the name
    box is not mid-edit.

    A name typed in another case than an existing category takes that
    category's spelling (pack_categories.canonical): `fantasy` beside an
    existing `Fantasy` would otherwise be a second folder on a
    case-sensitive share and a second category in the database.
    """
    htmx = bool(request.headers.get("hx-request"))
    plan = _unit_that_becomes_a_pack(jobs.current, unit_id)
    if plan is None:
        if htmx:
            return HTMLResponse(_no_precheck_category_html())
        return RedirectResponse("/admin/import", status_code=303)
    token = csrf_token_for(request)
    if plan.pack_set and plan.set_merges:
        # The cell was a note when the page was drawn; a stale page may
        # still post. Answer with what the cell should be now. Only a set
        # that MERGES is filed as one: a set of one archive and its cover
        # is that archive's own pack, filed by this box - refusing every
        # member here would throw that choice away and redraw the box
        # empty.
        return HTMLResponse(render_category_cell(plan, csrf_token=token))

    typed = category.strip()
    try:
        with _choosing_a_category(lock) as refused:
            if refused is not None:
                raise pack_categories.CategoryRefused(refused)
            pack_categories.set_for(
                config.config_path,
                unit_id=unit_id,
                category=pack_categories.canonical(typed, library_db.list_categories(conn)),
                source_name=plan.unit.display_name,
            )
    except pack_categories.CategoryRefused as exc:
        if htmx:
            return HTMLResponse(render_category_cell(plan, csrf_token=token, error=str(exc), attempted=typed))
        return notices.redirect(request, "/admin/import", category_unit=unit_id, category_error=str(exc))

    report = jobs.current.payload
    _refile(config, report, plan)
    # summary and payload move together - the same pairing every other
    # cell on this page keeps.
    jobs.revise_result(summary=render_dry_run_html(report), payload=report)
    if not htmx:
        return RedirectResponse("/admin/import", status_code=303)
    # And the Library cell beside it: the category says which library is
    # selected until one is chosen (planning/library_choice.py).
    return HTMLResponse(
        render_category_cell(plan, csrf_token=token)
        + render_name_cell(
            plan,
            csrf_token=token,
            warning=_name_warnings(report).get(unit_id, ""),
            oob=True,
        )
        + _library_cell_oob(report, plan, token)
    )


# --- pre-check: which library a pack goes into ---
#
# This cell is a select of the writable libraries, and the rule
# (planning/library_choice.py) only says which one it starts on: the
# library holding the category when only one writable library does, the
# default otherwise. Any other pick is kept in planning/pack_libraries.py,
# and the run creates the category in a library that lacks it. It copies
# the Category box's mechanics, out-of-band swaps included, rather than
# inventing its own.


def _no_precheck_library_html() -> str:
    """The same answer the other cells give, in the shape of a Library
    cell."""
    return (
        '<div class="name-cell-wrap library-cell"><p class="name-cell-error" role="alert">'
        "Prepare's list is gone. Press Prepare again to choose libraries."
        "</p></div>"
    )


def _unit_for_a_library(job, unit_id: str) -> IntakeUnitPlan | None:
    """The unit a URL names, if a library can be chosen for it: one that
    becomes a pack of its own, or one held because the library chosen for
    it cannot be written now (LIBRARY_NOT_WRITABLE), whose Action cell is
    where that is answered."""
    up = _planned_unit(job, unit_id)
    if up is None or up.destination is None:
        return None
    if becomes_its_own_pack(up) or NeedsAttentionReason.LIBRARY_NOT_WRITABLE in up.needs_attention_reasons:
        return up
    return None


def _wanted_library(libraries, typed: str):
    """The library a form names, if the cell offers it: one the pre-check
    found writable. 400 for anything else - the select offers nothing
    else, so it is a hand-made request."""
    wanted = libraries.option(pack_libraries.library_id(typed))
    if wanted is None or wanted.refusal:
        raise HTTPException(status_code=400, detail="Not a library this cell offers")
    return wanted


@router.post("/admin/import/units/{unit_id}/library")
@_one_edit_at_a_time
def set_planned_unit_library(
    unit_id: str,
    request: Request,
    library: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
) -> Response:
    """Choose which library one planned unit's pack is filed in.

    Any library that can be written, whether or not the category is in
    it: the run creates the category there. Choosing the library the rule
    would pick anyway takes a choice back, as `_UNSORTED` does a category
    - the default is never stored, so a new default applies to every row
    nobody chose for.

    Answers with its own cell and, out of band, the row's Pack name cell:
    a pack of the same name may already be in the library just picked,
    and that is said under the name box, as the Category box has it. A
    row held because the library chosen earlier cannot be written is let
    go by a library that can, and the cell says so; it moves into the
    Planned tables at the next page load, as a renamed clash does.
    """
    htmx = bool(request.headers.get("hx-request"))
    job = jobs.current
    plan = _unit_for_a_library(job, unit_id)
    if plan is None or job.payload.libraries is None:
        if htmx:
            return HTMLResponse(_no_precheck_library_html())
        return RedirectResponse("/admin/import", status_code=303)
    report = job.payload
    libraries = report.libraries
    token = csrf_token_for(request)
    if (plan.pack_set and plan.set_merges) or plan.library is None:
        return HTMLResponse(render_library_cell(plan, libraries=libraries, csrf_token=token))
    wanted = _wanted_library(libraries, library)
    held = NeedsAttentionReason.LIBRARY_NOT_WRITABLE in plan.needs_attention_reasons
    rule = library_choice.library_for(plan.destination.category, None, libraries)
    pack_libraries.set_for(
        config.config_path,
        unit_id=unit_id,
        library=None if wanted.id == rule.id else wanted.id,
        source_name=plan.unit.display_name,
    )
    _refile(config, report, plan)
    # A row let go of its hold is planned now, and the counts say so.
    revised = dataclasses_replace(report, summary=summarize(report.unit_plans))
    jobs.revise_result(summary=render_dry_run_html(revised), payload=revised)
    if not htmx:
        return RedirectResponse("/admin/import", status_code=303)
    if held:
        status = f"The run files it in “{plan.library.label}”." if plan.outcome is UnitOutcome.PLANNED else ""
        return HTMLResponse(render_library_cell(plan, libraries=libraries, csrf_token=token, status=status))
    return HTMLResponse(
        render_library_cell(plan, libraries=libraries, csrf_token=token)
        + render_name_cell(
            plan,
            csrf_token=token,
            warning=_name_warnings(revised).get(unit_id, ""),
            oob=True,
        )
    )


# --- pre-check: filing and tagging a pack set ---
#
# A set that merges is one pack, so it has one category and one list of tags, and
# both are chosen on the set's own row in "Pack sets" - its archives' rows say
# "with its pack set". The category is stored against the set's NAME
# (pack_sets.set_category), so a rename carries it; the tags are written through
# to every archive in the set (pack_tags), which is what the run already turns
# into the pack's tags.


def _pack_set_that_merges(job, name: str) -> tuple[DryRunReport, PackSetPlan] | None:
    """The report and the set a form names, if that set makes a pack of
    its own. A set of one archive and its cover does not - the archive's
    own row files and tags it - and a set that is not in the report any
    more was renamed or emptied since the page was drawn."""
    report = job.payload if job is not None and job.action == "precheck" else None
    if not isinstance(report, DryRunReport):
        return None
    plan = next((p for p in report.pack_sets if p.name == name), None)
    if plan is None or not plan.merges:
        return None
    return report, plan


def _set_archives(report: DryRunReport, plan: PackSetPlan) -> list[IntakeUnitPlan]:
    """The members a set's tags are written to: its archives, not its
    cover - a cover becomes no pack, so a tag on it would be applied to
    nothing (render_tags_cell)."""
    wanted = set(plan.member_unit_ids) - set(plan.cover_unit_ids)
    return [up for up in report.unit_plans if up.unit.unit_id in wanted]


def _pack_set_tags_response(
    request: Request,
    config: Config,
    jobs: PipelineJobRunner,
    report: DryRunReport,
    name: str,
    error: str = "",
) -> Response:
    """The set's Tags cell, re-read from the file - every unit's tags,
    then the sets re-described, so the union on the row is the one the
    run will act on. Summary and payload move together, as everywhere on
    this page."""
    chosen = pack_tags.load(config.config_path)
    for up in report.unit_plans:
        up.tags = list(chosen.get(up.unit.unit_id, ()))
    revised = _redescribe(config, report)
    jobs.revise_result(summary=render_dry_run_html(revised), payload=revised)
    if not request.headers.get("hx-request"):
        return RedirectResponse("/admin/import", status_code=303)
    plan = next((p for p in revised.pack_sets if p.name == name), None)
    if plan is None:
        # Renamed or emptied from another window between the two reads.
        return HTMLResponse(_no_precheck_tags_html())
    return HTMLResponse(render_pack_set_tags_cell(plan, csrf_token=csrf_token_for(request), error=error))


@router.post("/admin/import/pack-sets/category")
@_one_edit_at_a_time
def set_pack_set_category(
    request: Request,
    set_name: str = Form(...),
    category: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
    conn: sqlite3.Connection = Depends(get_db),
    lock: LibraryLock = Depends(get_library_lock),
) -> Response:
    """Choose where the pack a set makes is filed.

    Answers with its own cell and, out of band, the set's State cell -
    the warning there is about the folder `<category>/<set>`, so a new
    category can make one appear or clear. Nothing else on the row is
    redrawn: the Tags box beside this one may be mid-typing.

    A name typed in another case takes the existing category's spelling
    (pack_categories.canonical), as it does on an archive's row."""
    htmx = bool(request.headers.get("hx-request"))
    found = _pack_set_that_merges(jobs.current, set_name)
    if found is None:
        if htmx:
            return HTMLResponse(_no_precheck_category_html())
        return RedirectResponse("/admin/import", status_code=303)
    report, plan = found
    token = csrf_token_for(request)
    held_before = plan.library is not None and bool(plan.library.refusal)
    typed = category.strip()
    try:
        with _choosing_a_category(lock) as refused:
            if refused is not None:
                raise pack_categories.CategoryRefused(refused)
            pack_sets.set_category(
                config.config_path,
                name=set_name,
                category=pack_categories.canonical(typed, library_db.list_categories(conn)),
            )
    except pack_categories.CategoryRefused as exc:
        if htmx:
            return HTMLResponse(
                render_pack_set_category_cell(plan, csrf_token=token, error=str(exc), attempted=typed)
            )
        # The sets section's own error line, which is where a form
        # posted without JavaScript can be told what went wrong.
        return notices.redirect(request, "/admin/import", set_rename_error=str(exc))
    _refile_set_members(config, report, set_name)
    revised = _redescribe(config, report)
    jobs.revise_result(summary=render_dry_run_html(revised), payload=revised)
    if not htmx:
        return RedirectResponse("/admin/import", status_code=303)
    plan = next((p for p in revised.pack_sets if p.name == set_name), None)
    if plan is None:
        return HTMLResponse(_no_precheck_category_html())
    library = ""
    if library_column(revised.libraries) or held_before:
        # The category can decide the set's library, as it does a row's -
        # and the column is there while the set was held for its library.
        library = render_pack_set_library_cell(plan, libraries=revised.libraries, csrf_token=token, oob=True)
    return HTMLResponse(
        render_pack_set_category_cell(plan, csrf_token=token) + render_pack_set_state(plan, oob=True) + library
    )


@router.post("/admin/import/pack-sets/library")
@_one_edit_at_a_time
def set_pack_set_library(
    request: Request,
    set_name: str = Form(...),
    library: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
) -> Response:
    """Choose which library the pack a set makes is built in - on the
    set's row, as its category is, since a set that merges is one pack.

    Its archives are extracted into that library and merged there
    (execution/merge.py never crosses libraries), so every one of them is
    re-filed. Answers with its own cell and, out of band, the set's State
    cell - `<category>/<set>` may already be a pack in the library just
    picked - and every Pack set note the change moved: a set held because
    its library could not be written is let go by one that can."""
    htmx = bool(request.headers.get("hx-request"))
    found = _pack_set_that_merges(jobs.current, set_name)
    if found is None or found[0].libraries is None:
        if htmx:
            return HTMLResponse(_no_precheck_library_html())
        return RedirectResponse("/admin/import", status_code=303)
    report, plan = found
    libraries = report.libraries
    token = csrf_token_for(request)
    if plan.library is None:
        return HTMLResponse(render_pack_set_library_cell(plan, libraries=libraries, csrf_token=token))
    wanted = _wanted_library(libraries, library)
    rule = library_choice.library_for(plan.category, None, libraries)
    pack_sets.set_library(config.config_path, name=set_name, library=None if wanted.id == rule.id else wanted.id)
    notes_before = pack_set_notes(report)
    _refile_set_members(config, report, set_name)
    revised = _redescribe(config, dataclasses_replace(report, summary=summarize(report.unit_plans)))
    jobs.revise_result(summary=render_dry_run_html(revised), payload=revised)
    if not htmx:
        return RedirectResponse("/admin/import", status_code=303)
    plan = next((p for p in revised.pack_sets if p.name == set_name), None)
    if plan is None:
        return HTMLResponse(_no_precheck_library_html())
    return HTMLResponse(
        render_pack_set_library_cell(plan, libraries=libraries, csrf_token=token)
        + render_pack_set_state(plan, oob=True)
        + _cells_whose_note_changed(revised, notes_before, edited="", csrf_token=token)
    )


@router.post("/admin/import/pack-sets/technology")
@_one_edit_at_a_time
def set_pack_set_technology(
    request: Request,
    set_name: str = Form(...),
    technology: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
) -> Response:
    """Choose the print technology of the pack a set makes - on the set's
    row, as its category is. Stored against the set's name
    (pack_sets.set_technology), so a rename carries it; the run gives
    every archive in the set this one, so the merge leaves it on the
    pack."""
    htmx = bool(request.headers.get("hx-request"))
    found = _pack_set_that_merges(jobs.current, set_name)
    if found is None:
        if htmx:
            return HTMLResponse(_no_precheck_technology_html())
        return RedirectResponse("/admin/import", status_code=303)
    report, plan = found
    try:
        pack_sets.set_technology(
            config.config_path, name=set_name, technology=technology, found=plan.found_technology
        )
    except pack_technologies.TechnologyRefused as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    revised = _redescribe(config, report)
    jobs.revise_result(summary=render_dry_run_html(revised), payload=revised)
    if not htmx:
        return RedirectResponse("/admin/import", status_code=303)
    plan = next((p for p in revised.pack_sets if p.name == set_name), None)
    if plan is None:
        return HTMLResponse(_no_precheck_technology_html())
    return HTMLResponse(render_pack_set_technology_cell(plan, csrf_token=csrf_token_for(request)))


@router.post("/admin/import/pack-sets/tags")
@_one_edit_at_a_time
def add_pack_set_tag(
    request: Request,
    set_name: str = Form(...),
    name: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    """Give the pack a set makes one more tag - or several, a comma
    between them - by giving it to every archive in the set.

    A name the vocabulary refuses is refused once, not once per archive.
    An archive that already carries the most tags one unit may
    (pack_tags.MAX_TAGS_PER_UNIT) is named in the error; the others
    still take the tag, and the merge puts it on the pack either way."""
    found = _pack_set_that_merges(jobs.current, set_name)
    if found is None:
        if request.headers.get("hx-request"):
            return HTMLResponse(_no_precheck_tags_html())
        return RedirectResponse("/admin/import", status_code=303)
    report, plan = found
    errors: list[str] = []
    known = [*library_db.tag_names(conn), *plan.tags]
    for piece in library_db.split_typed_tags(name, known):
        try:
            pack_tags.clean(piece)
        except TagRefused as exc:
            errors.append(f"{piece}: {exc}" if piece != name.strip() else str(exc))
            continue
        for up in _set_archives(report, plan):
            try:
                pack_tags.add(
                    config.config_path,
                    unit_id=up.unit.unit_id,
                    name=piece,
                    source_name=up.unit.display_name,
                )
            except TagRefused as exc:
                errors.append(f"{up.unit.display_name}: {exc}")
    return _pack_set_tags_response(request, config, jobs, report, set_name, "; ".join(dict.fromkeys(errors)))


@router.post("/admin/import/pack-sets/tags/remove")
@_one_edit_at_a_time
def remove_pack_set_tag(
    request: Request,
    set_name: str = Form(...),
    name: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
) -> Response:
    """Take one tag off the pack a set makes - off every archive in it,
    since any one still carrying it would put it back on the pack."""
    found = _pack_set_that_merges(jobs.current, set_name)
    if found is None:
        if request.headers.get("hx-request"):
            return HTMLResponse(_no_precheck_tags_html())
        return RedirectResponse("/admin/import", status_code=303)
    report, plan = found
    for up in _set_archives(report, plan):
        pack_tags.remove(config.config_path, up.unit.unit_id, name)
    return _pack_set_tags_response(request, config, jobs, report, set_name)


# --- pre-check: a download that overlaps a pack ---
#
# A download sharing model files with a pack is more of that pack, or a
# pack of its own, and nothing happens to it until the operator says
# which. The choice is a word in a file beside the report
# (planning/overlap_choices.py), for the reason every other cell here is
# one: nothing has been accepted yet.


def _no_precheck_overlap_html() -> str:
    """_no_precheck_html's answer, in the shape of the choice cell."""
    return (
        '<div class="name-cell-wrap"><p class="name-cell-error" role="alert">'
        "Prepare's list is gone. Press Prepare again to choose."
        "</p></div>"
    )


def _overlapping_unit(job, unit_id: str) -> IntakeUnitPlan | None:
    """The unit a URL names, if the pre-check in the job slot found it
    overlapping a pack - the only kind of row with this choice."""
    up = _planned_unit(job, unit_id)
    verdict = up.content_verdict if up is not None else None
    if verdict is None or verdict.verdict is not ContentMatch.OVERLAP or verdict.pack is None:
        return None
    return up


@router.post("/admin/import/units/{unit_id}/overlap")
@_one_edit_at_a_time
def set_overlap_choice(
    unit_id: str,
    request: Request,
    choice: str = Form(""),
    placed: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
    conn: sqlite3.Connection = Depends(get_db),
    deletions: DownloadDeletions = Depends(get_download_deletions),
) -> Response:
    """Record what an overlapping download is to become - "add" its new
    files to the pack, "import" it as a pack of its own, or "" to take the
    choice back - and move its row to match.

    Where the row is decides the answer. In Attention required, or Adding
    to packs, the cell comes back carrying the row's Category and Tags
    boxes once "import" makes it a pack of its own - those tables have no
    such columns. Under a planned row's Pack name (`placed` = PLANNED_ROW)
    it comes back bare, and that row's own Category and Tags cells come
    with it out of band: boxes for "import", a note for anything else. The
    same row, and a box the operator has just left, so swapping them loses
    nothing typed.

    Refused for "add" on a download in a pack set: the set makes a new
    pack, so there is nothing to add it to. Said in the cell, and nothing
    is stored.

    A download in a pack set is one of the things its set waits for, so a
    choice re-describes the sets and answers with every Pack set note it
    changed, as the Pack set box does. Without it the set went on saying
    "held - the set is waiting for this file (Shares files with a pack)"
    after the choice had answered that, on every reload, until the next
    pre-check."""
    htmx = bool(request.headers.get("hx-request"))
    placed = PLANNED_ROW if placed == PLANNED_ROW else ""
    job = jobs.current
    plan = _overlapping_unit(job, unit_id)
    if plan is None:
        if htmx:
            return HTMLResponse(_no_precheck_overlap_html())
        return RedirectResponse("/admin/import", status_code=303)
    if choice not in ("", *overlap_choices.CHOICES):
        raise HTTPException(status_code=400, detail="Not a choice this cell offers")
    pack = plan.content_verdict.pack
    message = ""
    if choice == overlap_choices.ADD and plan.pack_set:
        message = (
            f"It is in the pack set “{plan.pack_set}”, which makes a new pack. Take it out of the set "
            "first, or import it as its own pack."
        )
    elif choice == overlap_choices.ADD:
        # Adding writes into the pack's own library.
        cannot_add = library_choice.add_refusal(job.payload.libraries, pack.name, pack.stl_out_path)
        if cannot_add:
            message = f"{cannot_add} Import it as its own pack instead."
    if message:
        if htmx:
            return HTMLResponse(
                render_overlap_cell(
                    plan,
                    csrf_token=csrf_token_for(request),
                    refused=message,
                    placed=placed,
                    libraries=job.payload.libraries,
                )
            )
        return RedirectResponse("/admin/import", status_code=303)

    if choice:
        overlap_choices.set_choice(
            config.config_path,
            unit_id=unit_id,
            choice=choice,
            pack_id=pack.pack_id,
            pack_name=pack.name,
            source_name=plan.unit.display_name,
        )
    else:
        overlap_choices.clear(config.config_path, unit_id)

    report = job.payload
    notes_before = pack_set_notes(report)
    updated = with_overlap_choice(plan, choice)
    unit_plans = [updated if up is plan else up for up in report.unit_plans]
    # The counts move with the row: an overlap chosen is no longer
    # "attention required", and the summary is what says so.
    revised = _redescribe(
        config, dataclasses_replace(report, unit_plans=unit_plans, summary=summarize(unit_plans))
    )
    # A choice can be what the download's set was waiting for, or stop
    # being it; the set's other downloads move with it.
    revised, set_moved = _replan(revised)
    jobs.revise_result(summary=render_dry_run_html(revised), payload=revised)
    if not htmx:
        return RedirectResponse("/admin/import", status_code=303)
    if _page_is_behind(request, revised, set_moved):
        return _whole_report(request, config, jobs, conn, deletions)
    token = csrf_token_for(request)
    sets = ""
    if updated.pack_set:
        # This row's own Pack set cell as well as its siblings': the note
        # under its box is the one that said the set was waiting for it.
        sets = render_pack_sets_html(revised, editable=True, csrf_token=token, oob=True) + (
            _cells_whose_note_changed(revised, notes_before, edited="", csrf_token=token)
        )
    cell = render_overlap_cell(updated, csrf_token=token, placed=placed, libraries=revised.libraries)
    if placed == PLANNED_ROW:
        cell += (
            render_category_cell(updated, csrf_token=token, oob=True)
            + _library_cell_oob(revised, updated, token)
            + render_technology_cell(updated, csrf_token=token, oob=True)
            + render_tags_cell(updated, csrf_token=token, oob=True)
        )
    return HTMLResponse(cell + sets)


# --- pre-check: putting a picture with the download it belongs to ---
#
# A picture no pairing pass could place gets a "Cover of…" choice on its
# own row, listing every download the pre-check does. Before this the
# only way was a pack set - the same name typed on two rows, and a set
# that waits on everything its archive waits for.


def _placeable_picture(job, unit_id: str) -> tuple[DryRunReport, str, IntakeUnitPlan | None] | None:
    """(the report, the picture's file name, its own plan) for a picture
    this pre-check lists - an unplaced one in Attention required, whose
    plan is returned, or one a previous choice already put with a
    download, which has no plan of its own (None). None when the pre-check
    in the job slot has no such picture."""
    report = job.payload if job is not None and job.action == "precheck" else None
    if not isinstance(report, DryRunReport):
        return None
    for up in report.unit_plans:
        if up.unit.unit_id == unit_id and is_cover_media(up.unit):
            return report, up.unit.display_name, up
    for placed_id, name, _up, _matched in placed_pictures(report):
        if placed_id == unit_id:
            return report, name, None
    return None


@router.post("/admin/import/units/{unit_id}/cover-of")
def set_cover_of(
    unit_id: str,
    request: Request,
    target: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
) -> Response:
    """Record which download a picture belongs with - or "" to take that
    back, which leaves it in the download folder - and answer with the
    cell.

    Taken back, it is recorded as left (cover_choices.leave), not
    forgotten: a picture only its bytes name, whose name fits one
    download, is put there by the scan, and a forgotten choice would let
    the next scan put it there again.

    Stored and not acted on: the next scan attaches the picture to that
    download as a sidecar (discovery/scanner._attach_placed), and a run
    makes its own scan first, so the run always does what the file says.
    Moving the row now as well would be a second, hand-made copy of what
    the scan does - the split every other pre-check edit keeps, where an
    edit annotates and the next scan re-sorts.

    Refused for a picture in a pack set: that box is on its row too, and
    the set would win. Said in the cell, and nothing is stored."""
    htmx = bool(request.headers.get("hx-request"))
    found = _placeable_picture(jobs.current, unit_id)
    if found is None:
        if htmx:
            return HTMLResponse(
                '<div class="name-cell-wrap"><p class="name-cell-error" role="alert">'
                "Prepare's list is gone. Press Prepare again to choose."
                "</p></div>"
            )
        return RedirectResponse("/admin/import", status_code=303)
    report, picture, plan = found
    candidates = cover_candidates(report)
    names = dict(candidates)
    if target and target not in names:
        raise HTTPException(status_code=400, detail="Not a download this list holds")
    token = csrf_token_for(request)
    if target and plan is not None and plan.pack_set:
        message = (
            f"It is in the pack set “{plan.pack_set}”, which already says where it goes. "
            "Take it out of the set first."
        )
        if htmx:
            return HTMLResponse(
                render_cover_of_cell(unit_id, picture, candidates=candidates, chosen="", csrf_token=token,
                                     refused=message)
            )
        return RedirectResponse("/admin/import", status_code=303)

    if target:
        cover_choices.set_for(
            config.config_path,
            unit_id=unit_id,
            target_unit_id=target,
            source_name=picture,
            target_name=names[target],
        )
    else:
        cover_choices.leave(config.config_path, unit_id=unit_id, source_name=picture)
    if not htmx:
        return RedirectResponse("/admin/import", status_code=303)
    return HTMLResponse(
        render_cover_of_cell(
            unit_id, picture, candidates=candidates, chosen=target, csrf_token=token, left=not target
        )
    )


# --- pre-check: deleting a download the library already holds ---
#
# A download CONTAINED in a pack is deleted by a run once proven, and
# Delete now does the same at once (webui/held_deletions.py). The very
# archive a pack was made from cannot be proven: a "Delete in the run" box
# lets the run delete it anyway, and Delete now asks in a pop-up first.


def _no_precheck_deletion_html() -> str:
    """_no_precheck_html's answer, in the shape of the Action cell of an
    Already in library row."""
    return (
        '<div class="name-cell-wrap"><p class="name-cell-error" role="alert">'
        "Prepare's list is gone. Press Prepare again to delete it from here."
        "</p></div>"
    )


def _already_held(job, unit_id: str) -> IntakeUnitPlan | None:
    """The row a URL names, if it is one Delete now or the box is offered
    on - out of the pre-check still in the job slot."""
    plan = _planned_unit(job, unit_id)
    return plan if plan is not None and can_be_deleted_now(plan) else None


@router.post("/admin/import/units/{unit_id}/delete-approval")
@_one_edit_at_a_time
def set_delete_approval(
    unit_id: str,
    request: Request,
    approved: list[str] = Form([]),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
    deletions: DownloadDeletions = Depends(get_download_deletions),
) -> Response:
    """Tick or untick "Delete in the run" for the archive a pack was made
    from. Stored against that pack (planning/delete_choices.py), and put
    on the plan in the job slot so the row and the Run confirmation say
    it at once.

    `approved` is a list because the form posts a hidden empty value
    before the box, so an unticked box still sends the field - the form
    with JavaScript off and htmx's `change` post alike."""
    htmx = bool(request.headers.get("hx-request"))
    job = jobs.current
    plan = _already_held(job, unit_id)
    if plan is None or not is_the_packs_archive(plan):
        if htmx:
            return HTMLResponse(_no_precheck_deletion_html())
        return RedirectResponse("/admin/import", status_code=303)
    tick = "yes" in approved
    pack = plan.same_archive
    if tick:
        delete_choices.approve(
            config.config_path,
            unit_id=unit_id,
            pack_id=pack.pack_id,
            pack_name=pack.name,
            source_name=plan.unit.display_name,
        )
    else:
        delete_choices.clear(config.config_path, unit_id)
    report = job.payload
    updated = dataclasses_replace(plan, delete_approved=tick)
    unit_plans = [updated if up is plan else up for up in report.unit_plans]
    revised = dataclasses_replace(report, unit_plans=unit_plans)
    jobs.revise_result(summary=render_dry_run_html(revised), payload=revised)
    if not htmx:
        return RedirectResponse("/admin/import", status_code=303)
    return HTMLResponse(
        render_deletion_cell(
            updated,
            csrf_token=csrf_token_for(request),
            state=deletions.state_of(unit_id, report.generated_at),
        )
    )


@router.post("/admin/import/units/{unit_id}/delete-now")
def delete_download_now(
    unit_id: str,
    request: Request,
    confirmed: str = Form(""),
    session=Depends(require_admin),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
    deletions: DownloadDeletions = Depends(get_download_deletions),
) -> Response:
    """Queue one download's deletion (webui/held_deletions.py) and answer
    with its cell, which then asks again every two seconds until there is
    an answer.

    The archive a pack was made from needs `confirmed`, which only the
    pop-up's form sends (delete_download_confirm below): nothing in it
    can be proven, so the operator's reading of that pop-up is the whole
    of the evidence."""
    htmx = bool(request.headers.get("hx-request"))
    job = jobs.current
    plan = _already_held(job, unit_id)
    if plan is None:
        if htmx:
            return HTMLResponse(_no_precheck_deletion_html())
        return RedirectResponse("/admin/import", status_code=303)
    if needs_confirmation(plan) and confirmed != "yes":
        # The row offers this kind only as a link to the pop-up, whose form
        # is what sends `confirmed`; a post without it came from elsewhere.
        raise HTTPException(status_code=400, detail="This download is deleted only from its confirmation")
    report_at = job.payload.generated_at
    state = deletions.request(plan, report_at=report_at, who=session["display_name"])
    if not htmx:
        return RedirectResponse("/admin/import", status_code=303)
    return HTMLResponse(_deletion_cell(plan, request, state))


@router.get("/admin/import/units/{unit_id}/delete-now")
def delete_download_now_status(
    unit_id: str,
    request: Request,
    session=Depends(require_admin),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
    deletions: DownloadDeletions = Depends(get_download_deletions),
) -> Response:
    """The cell again, as it is now - what a working cell asks for every
    two seconds. The answer stops asking once there is one."""
    job = jobs.current
    plan = _already_held(job, unit_id)
    if plan is None:
        return HTMLResponse(_no_precheck_deletion_html())
    return HTMLResponse(_deletion_cell(plan, request, deletions.state_of(unit_id, job.payload.generated_at)))


def _deletion_cell(plan: IntakeUnitPlan, request: Request, state) -> str:
    """A row's deletion cell, as Delete now's answers swap it in. A
    picture deleted from its row also empties the "Cover of…" box above
    it (out of band, by its id): there is nothing left to put with a
    pack, and the page drawn from now on leaves the box out as well."""
    cell = render_deletion_cell(plan, csrf_token=csrf_token_for(request), state=state)
    if state is not None and state.status == DELETED and deletable_picture(plan):
        cell += f'<div id="{cover_of_cell_id(plan.unit.unit_id)}" hx-swap-oob="true"></div>'
    return cell


@router.get("/admin/import/units/{unit_id}/delete-now/confirm")
def delete_download_confirm(
    unit_id: str,
    request: Request,
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
):
    """The pop-up Delete now opens for the archive a pack was made from:
    what would go, and that nothing in it was proven file by file. For a
    lone picture or clip nobody wants, Delete… opens the picture itself,
    large, with its name and size; for an Unrecognized item, its name and
    size. The row's link is marked data-fetch-modal, so base.html asks
    for this with HX-Request and gets the fragment alone; without
    JavaScript the same link is this page, whole."""
    plan = _already_held(jobs.current, unit_id)
    if plan is None or not needs_confirmation(plan):
        return RedirectResponse("/admin/import", status_code=303)
    unit = plan.unit
    files = [s.path for s in unit.sources] + [s.file.path for s in (*unit.cover_images, *unit.cover_videos)]
    pack_folder = ""
    if plan.same_archive is not None:
        # Inside its library, named by the library once there are several.
        pack = library_db.get_pack(conn, plan.same_archive.pack_id)
        pack_folder = (
            library_folders.shown_path(conn, pack) if pack is not None else plan.same_archive.stl_out_path
        )
    template = (
        "partials/download_delete_confirm.html"
        if request.headers.get("hx-request")
        else "admin/download_delete_confirm.html"
    )
    return render(
        request,
        template,
        {
            "plan": plan,
            "files": [path.name for path in files],
            "pictures": pictures_go_first(unit),
            "size": format_size(unit.total_size_bytes),
            "pack_folder": pack_folder,
            # A lone picture's pop-up shows it, large: the picture is
            # what the operator is confirming.
            "picture_url": f"/admin/import/units/{unit_id}/cover?size=full" if deletable_picture(plan) else "",
            "unrecognized": deletable_unrecognized(plan),
            "action_url": f"/admin/import/units/{unit_id}/delete-now",
            "user": session,
        },
    )
