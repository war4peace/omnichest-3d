"""The two Duplicates steps: the copies inside a pack, each beside the place
its files stay (execution/duplicates.py), and the packs and folders another
pack holds, in pairs, a tab and a page at a time
(execution/duplicate_pairs.py): there the admin picks and the page proposes.

One look finds both, and is one route under the copies' page; each step has its
own removal, the pairs' the copies' job with `pairs` set. Their options - a
pack left out of the copies' removal, the side of a pair that goes - are saved
as they are switched, and refused while either removal holds the library's
lock."""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from omnichest3d.config import Config
from omnichest3d.execution import duplicate_pairs as pairs_mod
from omnichest3d.execution import duplicates as duplicates_mod
from omnichest3d.library_folders import FolderState, LibraryFolder
from omnichest3d.report.render import format_size_short
from omnichest3d.webui import cleanup, cleanup_frame
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.admin_common import library_or_404, own_job_running
from omnichest3d.webui.cleanup_frame import Found, Job, StepPage, StepRequest
from omnichest3d.webui.deps import get_config, get_db, get_import_jobs, get_library_lock, require_admin
from omnichest3d.webui.going import picture_in, picture_of
from omnichest3d.webui.library_lock import LibraryLock
from omnichest3d.webui.pipeline_jobs import PipelineJobRunner, ProgressSnapshot
from omnichest3d.webui.templating import render

#: The tabs of the step for the packs another pack holds: the three kinds of
#: pair across packs (the copies inside a pack are the step before).
PAIR_TABS = {"same": pairs_mod.Kind.SAME, "inside": pairs_mod.Kind.INSIDE, "folders": pairs_mod.Kind.FOLDER}
_DUPLICATES_TABS = (
    ("same", "Identical packs"),
    ("inside", "Packs inside a bigger one"),
    ("folders", "Folders another pack holds"),
)
#: The pair tabs by name, which their one button takes from.
_PAIR_TAB_NAMES = "{}, {} and {}".format(*(label for _tab, label in _DUPLICATES_TABS))
_PAIRS_PER_PAGE = 100

#: Why a pick or a leave-out is not saved now: either removal holds the
#: library's lock, so it names neither.
DUPLICATES_REMOVING = "Duplicates are being removed: nothing can be picked until the removal has finished."


def pair_dom_id(pair: pairs_mod.Pair) -> str:
    """A pair's element id: its key, which names folders, is no id."""
    return "pair-" + hashlib.sha1(pair.key.encode("utf-8", "surrogateescape")).hexdigest()[:16]


def _pairs_page(listing: pairs_mod.Listing | None, show: str, page: int) -> tuple[list[pairs_mod.PairListed], int]:
    """One page of a pair tab: those going first, in the removal's order,
    then the rest. (the page's pairs, how many pages)."""
    if listing is None or show not in PAIR_TABS:
        return [], 0
    of_kind = listing.of_kind(PAIR_TABS[show])
    pages = max(1, -(-len(of_kind) // _PAIRS_PER_PAGE))
    page = min(max(page, 1), pages)
    return of_kind[(page - 1) * _PAIRS_PER_PAGE : page * _PAIRS_PER_PAGE], pages


def _side_picture(conn: sqlite3.Connection, side: pairs_mod.Side) -> str | None:
    if side.folder:
        return picture_in(conn, side.pack_id, side.folder, size="thumb")
    return picture_of(conn, side.pack_id, size="thumb")


def _removing(lock: LibraryLock, library: LibraryFolder) -> str:
    """A removal on the Duplicates page - the copies inside packs or the
    pairs across them - running in this library."""
    return own_job_running(lock, lib_lock.DUPLICATES, library, DUPLICATES_REMOVING)


def _pairs_place(back: str) -> tuple[str, str, int]:
    """Where the pairs' step is drawn, from `back` (cleanup.back_of): its
    place in the wizard, without the tab and the page of
    pairs - and the tab, and the page."""
    split = urlsplit(back)
    query = parse_qs(split.query)
    show = query.get("show", ["same"])[0]
    try:
        page = int(query.get("page", ["1"])[0])
    except ValueError:
        page = 1
    kept = "&".join(f"{k}={v[0]}" for k, v in query.items() if k not in ("show", "page"))
    return split.path + (f"?{kept}" if kept else ""), show if show in PAIR_TABS else "same", page


def _context(sr: StepRequest, state: FolderState, key: str, only: int | None = None) -> Found:
    """Either step of the duplicates look: `key` "duplicates", the copies
    inside each pack, each beside the place its files stay; or "pairs",
    the pairs across packs, a tab and a page at a time - which `back`
    says, as it says where the step is drawn. `only` draws one pack's
    pictures, for its box's redraw."""
    conn, library = sr.conn, sr.library
    back = cleanup.back_of(sr.back, library.id, key)
    place, show, page = _pairs_place(back) if key == "pairs" else (back, "copies", 1)
    record = duplicates_mod.load(sr.config.config_path, library) if not state.unavailable else None
    listing = duplicates_mod.listing(conn, library, record) if not state.unavailable else None
    pairs_record = pairs_mod.load(sr.config.config_path, library) if not state.unavailable else None
    pairs = pairs_mod.listing(conn, library, pairs_record) if not state.unavailable else None
    pictures: dict[tuple[int, str], str | None] = {}
    if key == "duplicates":
        for listed in listing.packs if listing else ():
            if only is not None and listed.pack_id != only:
                continue
            for copy in listed.copies:
                ending = listed.ending(copy) if copy.goes else None
                for folder in (copy.folder, copy.copy_of) + ((ending.place,) if ending else ()):
                    if (listed.pack_id, folder) not in pictures:
                        pictures[(listed.pack_id, folder)] = picture_in(conn, listed.pack_id, folder, size="thumb")
    page_pairs, pages = _pairs_page(pairs, show, page)
    for listed in page_pairs:
        for side in (listed.pair.first, listed.pair.second):
            if side.region not in pictures:
                pictures[side.region] = _side_picture(conn, side)
    going = dict.fromkeys(pairs_mod.Kind, 0)
    for listed in pairs.removing if pairs else ():
        going[listed.pair.kind] += 1
    counts = {tab: going[kind] for tab, kind in PAIR_TABS.items()}
    copies = cleanup.copies_line(listing) if record and listing else None
    across = cleanup.pairs_line(pairs) if pairs_record and pairs else None
    if key == "duplicates":
        looked_at, to_do = (record.looked_at if record else None), copies
    else:
        looked_at, to_do = (pairs_record.looked_at if pairs_record else None), across
    return Found(
        looked_at,
        to_do,
        {
            "listing": listing,
            "record": record,
            "pairs": pairs,
            "pairs_record": pairs_record,
            "copies_line": copies,
            "pairs_line": across,
            # A look made before a side counted its repeated files has no
            # count to show: the step asks for another.
            "repeats_unknown": pairs_record is not None
            and any(side.repeats is None for p in pairs_record.pairs for side in (p.first, p.second)),
            # A look made before it found every round.
            "rounds_unknown": pairs_record is not None and not pairs_record.in_rounds,
            "page_pairs": page_pairs,
            "page": min(max(page, 1), pages or 1),
            "pages": pages,
            # The tab's pairs, every page's, and where this page's start:
            # its list is headed "Pairs 101-200 of 340".
            "pairs_total": len(pairs.of_kind(PAIR_TABS[show])) if pairs is not None and show in PAIR_TABS else 0,
            "pairs_first": (min(max(page, 1), pages or 1) - 1) * _PAIRS_PER_PAGE + 1,
            "show": show,
            "place": place,
            "tabs": _DUPLICATES_TABS,
            "pair_tabs": _PAIR_TAB_NAMES,
            # Each removal's button by its name.
            "copies_button": duplicates_mod.REMOVE_BUTTON,
            "pairs_button": pairs_mod.REMOVE_BUTTON,
            "counts": counts,
            "pictures": pictures,
            "pair_id": pair_dom_id,
            "shape_labels": duplicates_mod.SHAPE_LABELS,
            "size": format_size_short,
            "removing": _removing(sr.lock, library),
        },
    )


def copies_context(sr: StepRequest, state: FolderState) -> Found:
    return _context(sr, state, "duplicates")


def pairs_context(sr: StepRequest, state: FolderState) -> Found:
    return _context(sr, state, "pairs")


class _DuplicatesProgress:
    """A look's or a removal's progress, in the import slot's panel shape."""

    def __init__(self, jobs: PipelineJobRunner) -> None:
        self._jobs = jobs

    def __call__(self, result: duplicates_mod.Looked | duplicates_mod.Removed | pairs_mod.Removed) -> None:
        if isinstance(result, duplicates_mod.Looked):
            so_far = (
                f"{result.folders:,} copies found inside packs; now the packs and folders another pack holds"
                if result.across and result.round <= 1
                else f"{result.folders:,} copies found inside packs, and {result.pairs_so_far:,} pairs; now the "
                f"pairs left once those are deleted, round {result.round}"
                if result.across
                else f"{result.folders:,} copies found so far"
            )
        elif isinstance(result, pairs_mod.Removed):
            so_far = f"{result.packs:,} packs and {result.folders:,} folders removed so far"
        else:
            so_far = f"{result.folders:,} folders removed so far"
        self._jobs.update_progress(
            ProgressSnapshot(
                log_lines=(), total=result.total, completed=result.visited, so_far=so_far, rate_note=None
            )
        )


def look(sr: StepRequest) -> Job:
    """Find the copies in every pack and the pairs across them from the
    index, and keep them: either step's look."""
    config, library, jobs = sr.config, sr.library, sr.import_jobs
    return Job(
        work=lambda cancel: duplicates_mod.look_for_duplicates(
            config, library.id, cancel=cancel, on_progress=_DuplicatesProgress(jobs)
        ),
    )


def remove_copies(sr: StepRequest, fingerprint: str) -> Job:
    """Remove the copies the step showed."""
    config, library, jobs, who = sr.config, sr.library, sr.import_jobs, sr.who
    return Job(
        work=lambda cancel: duplicates_mod.remove_duplicates(
            config, library.id, fingerprint, who=who, cancel=cancel, on_progress=_DuplicatesProgress(jobs)
        ),
    )


def remove_pairs(sr: StepRequest, fingerprint: str) -> Job:
    """Remove the side of each pair the step showed going."""
    config, library, jobs, who = sr.config, sr.library, sr.import_jobs, sr.who
    return Job(
        work=lambda cancel: pairs_mod.remove_pairs(
            config, library.id, fingerprint, who=who, cancel=cancel, on_progress=_DuplicatesProgress(jobs)
        ),
    )


def copies_place(folder_id: int, show: str | None, page: int) -> str:
    """Where the copies' old page leads: the copies' step in Clean up
    this library; a pair tab's link from before the steps were two, the
    pairs' step at that tab."""
    if show in PAIR_TABS:
        return pairs_place(folder_id, show, page)
    return cleanup.wizard_url(folder_id, "duplicates")


def pairs_place(folder_id: int, show: str | None, page: int) -> str:
    """The pairs' step in Clean up this library, at its tab and its page of
    pairs: where its old page leads, and where a pick returns. No tab
    named, the step at its first."""
    place = cleanup.wizard_url(folder_id, "pairs")
    if show not in PAIR_TABS:
        return place
    return place + f"&show={show}" + (f"&page={page}" if page > 1 else "")


# --- their options, saved as they are switched -------------------------------

options = APIRouter()


@options.post("/admin/libraries/{folder_id}/duplicates/leave-out")
def leave_out_duplicates(
    folder_id: int,
    request: Request,
    pack_id: int = Form(...),
    value: str = Form(""),
    back: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    import_jobs: PipelineJobRunner = Depends(get_import_jobs),
    lock: LibraryLock = Depends(get_library_lock),
):
    """One pack left out of the removal, or put back, saved as its box is
    switched: its own section comes back for htmx, and the line above the
    list with it, since what Remove them takes has changed. Not while
    Remove them runs: the section comes back as it was saved, the box
    with it, saying why."""
    library = library_or_404(conn, folder_id)
    refused = bool(_removing(lock, library))
    if not refused:
        duplicates_mod.leave_out(config.config_path, library, pack_id, value == "on")
    if not request.headers.get("hx-request"):
        return RedirectResponse(cleanup.back_of(back, folder_id, "duplicates"), status_code=303)
    sr = StepRequest(request, session, config, conn, import_jobs, lock, library, back)
    one = replace(COPIES, context=lambda sr, state: _context(sr, state, "duplicates", only=pack_id))
    context = cleanup_frame.drawn(one, sr)
    listed = next((p for p in context["listing"].packs if p.pack_id == pack_id), None) if context["listing"] else None
    return render(
        request, "partials/duplicates_pack.html", {**context, "listed": listed, "oob": True, "refused": refused}
    )


@options.post("/admin/libraries/{folder_id}/duplicates/choose")
def choose_duplicate(
    folder_id: int,
    request: Request,
    pair: str = Form(...),
    goes: str = Form(""),
    show: str = Form("same"),
    page: int = Form(1),
    back: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    import_jobs: PipelineJobRunner = Depends(get_import_jobs),
    lock: LibraryLock = Depends(get_library_lock),
):
    """Which side of one pair goes, or neither, saved as it is picked. For
    htmx the pair comes back, with every other pair on its page whose
    outcome the choice changed, the tabs' counts and the line above the
    list - out of band, since a side can go only while what it is proved
    by stays."""
    library = library_or_404(conn, folder_id)
    record = pairs_mod.load(config.config_path, library)
    chosen = next((p for p in record.pairs if p.key == pair), None) if record is not None else None
    if chosen is None or goes not in (pairs_mod.FIRST, pairs_mod.SECOND, pairs_mod.NEITHER):
        raise HTTPException(status_code=404)
    side = chosen.side(goes)
    if side is not None and not side.removable:
        raise HTTPException(status_code=400, detail=side.stays)
    before = pairs_mod.listing(conn, library, record)
    # Not while a removal runs: the pair comes back as it was saved - its
    # radio with it, for htmx does not swap a refusal's 4xx - saying why.
    refused = bool(_removing(lock, library))
    if not refused:
        pairs_mod.choose(conn, library.id, chosen, goes, session["user_id"])
    # Its tab and page of pairs, from where it was picked: a form without
    # `back` names them alone.
    back = back or pairs_place(folder_id, show, page)
    if not request.headers.get("hx-request"):
        return RedirectResponse(cleanup.back_of(back, folder_id, "pairs"), status_code=303)
    context = cleanup_frame.drawn(PAIRS, StepRequest(request, session, config, conn, import_jobs, lock, library, back))
    was = {listed.pair.key: listed.drawn for listed in before.pairs}
    this = next((listed for listed in context["page_pairs"] if listed.pair.key == pair), None)
    if this is None:
        this = next(listed for listed in context["pairs"].pairs if listed.pair.key == pair)
        for each in (this.pair.first, this.pair.second):
            context["pictures"].setdefault(each.region, _side_picture(conn, each))
    changed = [
        listed
        for listed in context["page_pairs"]
        if listed.pair.key != pair and was.get(listed.pair.key) != listed.drawn
    ]
    return render(
        request,
        "partials/duplicates_pair.html",
        {**context, "listed": this, "changed": changed, "oob": True, "refused": refused},
    )


COPIES = StepPage(
    cleanup.STEP["duplicates"],
    "partials/duplicates_body.html",
    copies_context,
    look,
    remove_copies,
    act_path="/remove",
    options=options,
    place=copies_place,
)
PAIRS = StepPage(
    cleanup.STEP["pairs"],
    "partials/pairs_body.html",
    pairs_context,
    look,
    remove_pairs,
    act_address="/admin/libraries/{id}/duplicates/remove-pairs",
    place=pairs_place,
)
