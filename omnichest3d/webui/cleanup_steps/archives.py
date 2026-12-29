"""The Archives step (its frame): what the last look found each archive inside
the library's packs to be - a copy of what the library holds, one holding files
it lacks, one that does not open, one kept as it is
(execution/archives_in_packs.py) - and its one action, which extracts the
archives holding files the library lacks, removes the copies and deletes the
packs that go with an archive that does not open
(execution/archives_action.py). Its look opens nothing and holds no lock: it
only reads the library, and pulls a nested archive out into stl_tmp alone."""

from __future__ import annotations

from omnichest3d.execution import archives_action
from omnichest3d.execution import archives_in_packs as archives_mod
from omnichest3d.library_folders import FolderState
from omnichest3d.report.render import format_size_short
from omnichest3d.webui import cleanup, going
from omnichest3d.webui.cleanup_frame import Found, Job, StepPage, StepRequest
from omnichest3d.webui.pipeline_jobs import ProgressSnapshot


def context(sr: StepRequest, state: FolderState) -> Found:
    """The last look's record, as it stands now: what each archive is."""
    record = archives_mod.load(sr.config.config_path, sr.library) if not state.unavailable else None
    listing = archives_mod.listing(sr.conn, sr.library, record) if not state.unavailable else None
    line = cleanup.archives_line(listing) if record and listing else None
    goes = [a for a in listing.broken if a.pack_goes] if listing else []
    return Found(
        record.looked_at if record else None,
        line,
        {
            "listing": listing,
            "record": record,
            "archives_line": line,
            # Each pack that goes, as every list of packs going draws one.
            "packs_going": going.packs(sr.conn, [a.archive.pack_id for a in goes]),
            "act_button": archives_action.ACT_BUTTON,
            "size": format_size_short,
        },
    )


def look(sr: StepRequest) -> Job:
    """List every archive in the library's packs and keep what each is."""
    config, library, jobs = sr.config, sr.library, sr.import_jobs

    def looked(result: archives_mod.Looked) -> None:
        found = result.found
        so_far = (
            f"{found[archives_mod.Verdict.COPY]:,} copies and "
            f"{found[archives_mod.Verdict.OPEN]:,} to extract found so far"
        )
        jobs.update_progress(
            ProgressSnapshot(
                log_lines=(), total=result.total, completed=result.visited, so_far=so_far, rate_note=None
            )
        )

    return Job(
        work=lambda cancel: archives_mod.look_at_archives(config, library.id, cancel=cancel, on_progress=looked),
    )


def act(sr: StepRequest, fingerprint: str) -> Job:
    """Do what the page showed - the list whose fingerprint is
    `fingerprint`: extract the archives holding files the library lacks,
    remove those that are copies, and delete the packs that go with an
    archive that does not open."""
    config, library, jobs, who = sr.config, sr.library, sr.import_jobs, sr.who

    def removed(result: archives_action.Removed) -> None:
        so_far = f"{result.opened:,} extracted and {result.archives:,} deleted as copies so far"
        jobs.update_progress(
            ProgressSnapshot(
                log_lines=(), total=result.total, completed=result.visited, so_far=so_far, rate_note=None
            )
        )

    return Job(
        work=lambda cancel: archives_action.remove_archives(
            config, library.id, fingerprint, who=who, cancel=cancel, on_progress=removed
        ),
    )


PAGE = StepPage(
    cleanup.STEP["archives"],
    "partials/archives_body.html",
    context,
    look,
    act,
    act_path="/remove",
)
