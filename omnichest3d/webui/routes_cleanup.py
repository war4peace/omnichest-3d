"""The routes every clean-up step is served by: four for each step, added in a loop
over its declaration, at the addresses each step has always had.

| Route              | Does                                                         |
|--------------------|--------------------------------------------------------------|
| GET  {page}        | leads to its place in Clean up this library                  |
| GET  {page}/body   | its body, for its own poll                                   |
| POST {page}/look   | starts its look; back where it was pressed                   |
| POST {page}{act}   | starts its action, held to the fingerprint it was drawn with |

A step has no page of its own at {page}: its list and its button, Clean up this
library draws, and its description is the (i) after the step's name.

The Windows names step's action is made in the request, not by a job,
and draws the step with what it did; Junk's and the Duplicates steps'
options have routes of their own, on their module's `options` router. The
two Duplicates steps share one look, under the copies' page. Clean up
this library's two routes are here too: the wizard draws the step open
through the same frame.

What a step draws and what its look and its action run are its own
module's (webui/cleanup_steps/); everything around them is the frame's
(webui/cleanup_frame.py).
"""

from __future__ import annotations

import sqlite3
from dataclasses import replace

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution.library_import import RUNNING
from omnichest3d.webui import cleanup, cleanup_frame, notices
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.admin_common import _busy_notice, library_or_404
from omnichest3d.webui.auth import csrf_token_for
from omnichest3d.webui.cleanup_frame import StepPage, StepRequest
from omnichest3d.webui.cleanup_steps import PAGES
from omnichest3d.webui.cleanup_steps.duplicates import PAIR_TABS
from omnichest3d.webui.deps import get_config, get_db, get_import_jobs, get_library_lock, require_admin
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.library_lock import LibraryLock
from omnichest3d.webui.pipeline_jobs import PipelineJobRunner
from omnichest3d.webui.templating import render

router = APIRouter(route_class=FormRoute)


def _page_route(defined: StepPage):
    def step_page(
        folder_id: int,
        show: str | None = None,
        page: int = 1,
        session=Depends(require_admin),
        conn: sqlite3.Connection = Depends(get_db),
    ):
        """The step's old page: its place in Clean up this library, at the
        tab and the page of pairs `?show=&page=` name for a step that has
        them."""
        library_or_404(conn, folder_id)
        if defined.place is not None:
            return RedirectResponse(defined.place(folder_id, show, page), status_code=303)
        return RedirectResponse(cleanup.wizard_url(folder_id, defined.step.key), status_code=303)

    return step_page


def _body_route(page: StepPage):
    def step_body(
        folder_id: int,
        request: Request,
        back: str = "",
        session=Depends(require_admin),
        config: Config = Depends(get_config),
        conn: sqlite3.Connection = Depends(get_db),
        import_jobs: PipelineJobRunner = Depends(get_import_jobs),
        lock: LibraryLock = Depends(get_library_lock),
    ):
        """The step drawn again, for its own poll while its look or its
        action runs or its look waits for the slot, in the wizard
        (`back`)."""
        library = library_or_404(conn, folder_id)
        sr = StepRequest(request, session, config, conn, import_jobs, lock, library, back)
        return render(request, page.body, cleanup_frame.drawn(page, sr))

    return step_body


def _look_route(page: StepPage, sharing: list[StepPage]):
    def step_look(
        folder_id: int,
        request: Request,
        back: str = Form(""),
        session=Depends(require_admin),
        config: Config = Depends(get_config),
        conn: sqlite3.Connection = Depends(get_db),
        import_jobs: PipelineJobRunner = Depends(get_import_jobs),
        lock: LibraryLock = Depends(get_library_lock),
    ):
        """Its look - pressed, or started by the step itself. Back to
        where it was pressed, which draws the look as it goes: for a
        look two steps share, the one `back` names."""
        library = library_or_404(conn, folder_id)
        sr = StepRequest(request, session, config, conn, import_jobs, lock, library, back)
        busy = cleanup_frame.start(sr, page.step, page.look(sr), acting=False)
        key = next(
            (other.step.key for other in sharing[1:] if cleanup.back_of(back, folder_id, other.step.key) == back),
            page.step.key,
        )
        return cleanup_frame.back_to_step(request, back, library, key, busy)

    return step_look


def _act_route(page: StepPage):
    def step_act(
        folder_id: int,
        request: Request,
        fingerprint: str = Form(""),
        back: str = Form(""),
        session=Depends(require_admin),
        config: Config = Depends(get_config),
        conn: sqlite3.Connection = Depends(get_db),
        import_jobs: PipelineJobRunner = Depends(get_import_jobs),
        lock: LibraryLock = Depends(get_library_lock),
    ):
        """Do what the step showed - the list whose fingerprint the page
        was drawn with. Back to the step, which draws the action as it
        goes and then its result; a slot or a lock that is taken goes to
        its notice there."""
        library = library_or_404(conn, folder_id)
        sr = StepRequest(request, session, config, conn, import_jobs, lock, library, back)
        busy = cleanup_frame.start(sr, page.step, page.act(sr, fingerprint), acting=True)
        return cleanup_frame.back_to_step(request, back, library, page.step.key, busy)

    return step_act


def _in_request_route(page: StepPage):
    def step_act(
        folder_id: int,
        request: Request,
        shown: str = Form("[]"),
        back: str = Form(""),
        session=Depends(require_admin),
        config: Config = Depends(get_config),
        conn: sqlite3.Connection = Depends(get_db),
        import_jobs: PipelineJobRunner = Depends(get_import_jobs),
        lock: LibraryLock = Depends(get_library_lock),
    ):
        """Do what the step showed, in the request and holding the step's
        library lock, and draw the step again with what was done and what
        was kept, and why: the body alone, where it was pressed, and without
        JavaScript, Clean up this library with the step open so drawn.
        Recorded as the step's action, run to its end or not. The library
        not there or read-only draws the step as it is, with the library's
        sentence; the lock taken draws it with its holder's. The share is
        asked once, and the step drawn with that answer, done or not."""
        library = library_or_404(conn, folder_id)
        sr = StepRequest(request, session, config, conn, import_jobs, lock, library, back)
        refused = library_folders.refusal(conn, library, page.step.doing)
        if refused:
            return _in_place(sr, page, refused, cleanup_frame.drawn(page, sr, refused=refused))
        with lock.held_by(page.step.holder, library.id) as blocked_by:
            if blocked_by is not None:
                held = cleanup_frame.drawn(page, sr, refusal=lib_lock.busy_message(blocked_by), refused=refused)
                return _in_place(sr, page, refused, held)
            finished = False
            try:
                result = page.act_in_request(sr, shown)
                finished = True
            finally:
                library_db.mark_cleanup_acted(conn, library.id, page.step.key, finished=finished)
        return _in_place(sr, page, refused, cleanup_frame.drawn(page, sr, result=result, refused=refused))

    return step_act


def _in_place(sr: StepRequest, page: StepPage, refused: library_folders.Refusal, drawn: dict):
    """The step `drawn` where its action was pressed (htmx); without
    JavaScript, Clean up this library with the step open, so drawn."""
    if sr.request.headers.get("hx-request"):
        return render(sr.request, page.body, drawn)
    return _clean_up_page(sr, page.step.key, refused=refused, drawn=drawn)


def _add(page: StepPage) -> None:
    address = page.step.page.replace("{id}", "{folder_id}")
    key = page.step.key
    act = _act_route(page) if page.act is not None else _in_request_route(page)
    router.add_api_route(address, _page_route(page), methods=["GET"], name=f"{key}_page")
    router.add_api_route(f"{address}/body", _body_route(page), methods=["GET"], name=f"{key}_body")
    # A look two steps share has one route, under the first one's page
    # (cleanup.look_url; PAGES is in STEPS' order): the copies' and the
    # pairs'.
    sharing = [other for other in PAGES.values() if other.step.look == page.step.look]
    if sharing[0] is page:
        router.add_api_route(f"{address}/look", _look_route(page, sharing), methods=["POST"], name=f"{key}_look")
    act_address = page.act_url().replace("{id}", "{folder_id}")
    router.add_api_route(act_address, act, methods=["POST"], name=f"{key}_act")
    if page.options is not None:
        router.include_router(page.options)


for _page in PAGES.values():
    _add(_page)


# --- Clean up this library ---


@router.get("/admin/libraries/{folder_id}/cleanup")
def clean_up_library(
    folder_id: int,
    request: Request,
    step: str = "",
    after: str = "",
    show: str = "",
    page: int = 1,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    import_jobs: PipelineJobRunner = Depends(get_import_jobs),
    lock: LibraryLock = Depends(get_library_lock),
):
    """Clean up this library: the checks as steps, in order, the step open
    the one asked for (`step`) or the first neither done nor skipped -
    never stored (webui/cleanup.py). `after` is Next's and Skip's: the
    first such step after that one, its address made the page's own."""
    # What the press that brought the person here said
    # (webui/notices.py), once: no longer in the address.
    said = notices.taken(request)
    library = library_or_404(conn, folder_id)
    sr = StepRequest(request, session, config, conn, import_jobs, lock, library)
    return _clean_up_page(sr, step, after=after, show=show, page=page, busy=said.get("busy", ""))


def _clean_up_page(
    sr: StepRequest,
    step: str,
    *,
    after: str = "",
    show: str = "",
    page: int = 1,
    busy: str = "",
    refused: library_folders.Refusal | None = None,
    drawn: dict | None = None,
):
    """Clean up this library, the step open `step` or the first neither
    done nor skipped. The step open is drawn by its own module, its forms
    returning to its place in the wizard, and each step's name has its
    (i); or, given `drawn`, as its action made in the request drew it.
    The share is asked once: a library that is not there is said so of
    the whole page, and otherwise the answer is the open step's, said in
    its word. `refused` is the answer the request already had."""
    request, conn, library = sr.request, sr.conn, sr.library
    if refused is None:
        refused = library_folders.refusal(conn, library, "cleaned up")
    else:
        refused = replace(refused, doing="cleaned up")
    context: dict = {
        "library": library,
        "states": [],
        "open": None,
        "body": None,
        "unavailable": refused.sentence if refused.found.unavailable else "",
        "busy_notice": _busy_notice(request.app.state, busy, {"import": sr.import_jobs}, sr.lock) if busy else None,
        "csrf_token": csrf_token_for(request),
        "user": sr.session,
    }
    if refused.found.unavailable:
        return render(request, "admin/import_cleanup.html", context)
    states = cleanup.step_states(conn, sr.config, library, sr.import_jobs.current)
    if after in cleanup.STEP:
        return RedirectResponse(cleanup.wizard_url(library.id, cleanup.first_open(states, after)), status_code=303)
    opened = step if step in cleanup.STEP else cleanup.first_open(states)
    if opened is not None:
        shown = PAGES[opened]
        if drawn is None:
            back = cleanup.wizard_url(library.id, opened)
            if opened == "pairs" and show in PAIR_TABS:
                back += f"&show={show}" + (f"&page={page}" if page > 1 else "")
            drawn = cleanup_frame.drawn(shown, replace(sr, back=back), refused=refused)
        context = {**drawn, **context, "body": shown.body}
    finished = cleanup.finished_line(states) if opened is None else None
    return render(
        request, "admin/import_cleanup.html", {**context, "states": states, "open": opened, "finished": finished}
    )


@router.post("/admin/libraries/{folder_id}/cleanup/skip")
def skip_cleanup_step(
    folder_id: int,
    step: str = Form(...),
    session=Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db),
    import_jobs: PipelineJobRunner = Depends(get_import_jobs),
):
    """Skip this step: kept on the library until the step's next look, and
    the wizard opens the next step neither done nor skipped. Not while the
    step's own look or action runs - it stays."""
    library = library_or_404(conn, folder_id)
    if step not in cleanup.STEP:
        raise HTTPException(status_code=400, detail="No such step")
    job = import_jobs.current
    if (
        job is not None
        and job.status == RUNNING
        and cleanup.STEP[step].owns(job)
        and job.folder_id == library.id
    ):
        return RedirectResponse(cleanup.wizard_url(folder_id, step), status_code=303)
    library_db.mark_cleanup_skipped(conn, library.id, step)
    return RedirectResponse(f"/admin/libraries/{folder_id}/cleanup?after={step}", status_code=303)
