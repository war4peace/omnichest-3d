"""The Junk step (its frame): what counts as junk in the library, what the
last look found that its options call junk, and the packs holding no model
(execution/junk.py).

Its options - each kind of junk, and what happens to a pack holding no model
- are saved as they are switched, by routes of their own, and refused while
Remove them runs: it removes by them as they were when it started."""

from __future__ import annotations

import sqlite3
from dataclasses import replace

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution import junk as junk_mod
from omnichest3d.execution.junk import JunkKind, JunkRemoved, Looked, Modelless
from omnichest3d.library_folders import FolderState, LibraryFolder
from omnichest3d.report.render import format_size_short
from omnichest3d.webui import cleanup, cleanup_frame, going
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.admin_common import library_or_404, own_job_running
from omnichest3d.webui.cleanup_frame import Found, Job, StepPage, StepRequest
from omnichest3d.webui.deps import get_config, get_db, get_import_jobs, get_library_lock, require_admin
from omnichest3d.webui.library_lock import LibraryLock
from omnichest3d.webui.pipeline_jobs import PipelineJobRunner, ProgressSnapshot
from omnichest3d.webui.templating import render

#: Why an option is not saved now.
JUNK_REMOVING = "Remove them is running: no option can change until it has finished."


def _removing(lock: LibraryLock, library: LibraryFolder) -> str:
    """Remove them running in this library: it removes by the kinds and
    the option for packs holding no model as they were when it started."""
    return own_job_running(lock, lib_lock.JUNK, library, JUNK_REMOVING)


def context(sr: StepRequest, state: FolderState) -> Found:
    """The options, what the last look found that they call junk, and the
    packs holding no model."""
    record = junk_mod.load(sr.config.config_path, sr.library) if not state.unavailable else None
    listing = junk_mod.listing(sr.conn, sr.library, record) if not state.unavailable else None
    line = cleanup.junk_line(listing) if record and listing else None
    return Found(
        record.looked_at if record else None,
        line,
        {
            "listing": listing,
            "record": record,
            "junk_line": line,
            "kind_labels": junk_mod.KIND_LABELS,
            "kind_help": junk_mod.KIND_HELP,
            "kind_short": junk_mod.KIND_SHORT,
            "modelless_labels": junk_mod.MODELLESS_LABELS,
            # Each pack that goes, as every list of packs going draws one.
            "packs_going": going.packs(sr.conn, [p.pack_id for p in (listing.going if listing else ())]),
            "size": format_size_short,
            # The options are drawn disabled while Remove them runs.
            "removing": _removing(sr.lock, sr.library),
            "refused": "",
        },
    )


class _JunkProgress:
    """A look's or a removal's progress, in the import slot's panel shape."""

    def __init__(self, jobs: PipelineJobRunner) -> None:
        self._jobs = jobs

    def __call__(self, result: Looked | JunkRemoved) -> None:
        if isinstance(result, Looked):
            folders = result.found[junk_mod.JunkKind.EMPTY_FOLDERS]
            files = sum(result.found.values()) - folders
            so_far = f"{files:,} junk files and {folders:,} empty folders found so far"
            # The files whose names look like junk, then each pack walked
            # for its empty folders.
            total, completed = result.total + result.packs, result.visited + result.walked
        else:
            removed, deleted = sum(result.files.values()), len(result.packs_deleted)
            so_far = (
                f"{removed:,} files and {result.folders:,} empty folders removed, {deleted:,} packs deleted so far"
            )
            total, completed = result.total, result.visited
        self._jobs.update_progress(
            ProgressSnapshot(log_lines=(), total=total, completed=completed, so_far=so_far, rate_note=None)
        )


def look(sr: StepRequest) -> Job:
    """Read every file named like junk, and keep what is."""
    config, library, jobs = sr.config, sr.library, sr.import_jobs
    return Job(
        work=lambda cancel: junk_mod.look_for_junk(config, library.id, cancel=cancel, on_progress=_JunkProgress(jobs)),
    )


def act(sr: StepRequest, fingerprint: str) -> Job:
    """Remove what the page showed: the list whose fingerprint is
    `fingerprint`."""
    config, library, jobs, who = sr.config, sr.library, sr.import_jobs, sr.who
    return Job(
        work=lambda cancel: junk_mod.remove_junk(
            config, library.id, fingerprint, who=who, cancel=cancel, on_progress=_JunkProgress(jobs)
        ),
    )


# --- its options, saved as they are switched ----------------------------------

options = APIRouter()


def _switched(sr: StepRequest, refused: str = ""):
    """An option saved: the body comes back redrawn for htmx; without
    JavaScript, the page it was switched on. `refused` is the option not
    saved because Remove them runs - `kind` or `modelless` - drawn as it
    was saved, *Not saved.* beside it."""
    if not sr.request.headers.get("hx-request"):
        return RedirectResponse(cleanup.back_of(sr.back, sr.library.id, "junk"), status_code=303)
    # Read again: the library's row holds the option just saved.
    sr = replace(sr, library=library_or_404(sr.conn, sr.library.id))
    return render(sr.request, PAGE.body, {**cleanup_frame.drawn(PAGE, sr), "refused": refused})


@options.post("/admin/libraries/{folder_id}/junk/kind")
def switch_junk_kind(
    folder_id: int,
    request: Request,
    kind: str = Form(...),
    value: str = Form(""),
    back: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    import_jobs: PipelineJobRunner = Depends(get_import_jobs),
    lock: LibraryLock = Depends(get_library_lock),
):
    """One kind of junk switched on or off, saved as it is pressed: on
    when its box is ticked - the box's "on" comes after the hidden "off"
    and wins. Not while Remove them runs."""
    library = library_or_404(conn, folder_id)
    try:
        switched = JunkKind(kind)
    except ValueError:
        raise HTTPException(status_code=400, detail="No such kind") from None
    sr = StepRequest(request, session, config, conn, import_jobs, lock, library, back)
    if _removing(lock, library):
        return _switched(sr, refused="kind")
    junk_mod.switch_kind(conn, library, switched, value == "on")
    return _switched(sr)


@options.post("/admin/libraries/{folder_id}/junk/modelless")
def choose_modelless(
    folder_id: int,
    request: Request,
    choice: str = Form(...),
    back: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    import_jobs: PipelineJobRunner = Depends(get_import_jobs),
    lock: LibraryLock = Depends(get_library_lock),
):
    """What happens to the library's packs holding no model, saved as it
    is chosen. Not while Remove them runs."""
    library = library_or_404(conn, folder_id)
    try:
        chosen = Modelless(choice)
    except ValueError:
        raise HTTPException(status_code=400, detail="No such choice") from None
    sr = StepRequest(request, session, config, conn, import_jobs, lock, library, back)
    if _removing(lock, library):
        return _switched(sr, refused="modelless")
    library_db.set_library_folder_modelless_packs(conn, library.id, chosen.value)
    return _switched(sr)


PAGE = StepPage(
    cleanup.STEP["junk"],
    "partials/junk_body.html",
    context,
    look,
    act,
    act_path="/remove",
    options=options,
)
