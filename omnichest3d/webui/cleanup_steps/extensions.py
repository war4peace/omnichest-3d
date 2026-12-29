"""The Extensions and dates step (its frame): the files in the library's packs
whose name has no extension, or the wrong one, each with the name it gets, and
the files dated in the future, each with the date it gets, and one button for the
three lists.

Its lists are the index's own, worked out as the page is drawn (`Step.live`); its
look is the read made once of the files the index read before it could tell what
they hold, and waits for its button. The look holds no lock while it reads - it
changes nothing on the share - and takes the library's to read again the packs of
files that changed since the index read them."""

from __future__ import annotations

from omnichest3d import content_kinds
from omnichest3d.execution import future_dates, wrong_extensions
from omnichest3d.execution.lost_extensions import Added, look_into, lost_extensions
from omnichest3d.library_folders import FolderState
from omnichest3d.report.render import format_size_short
from omnichest3d.webui import cleanup
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.cleanup_frame import Found, Job, StepPage, StepRequest
from omnichest3d.webui.pipeline_jobs import PipelineJobRunner, ProgressSnapshot

#: The archive kinds a wrong extension may hide, for their own listing on
#: the page (look_into).
_ARCHIVE_KINDS = {"zip": content_kinds.ZIP, "rar": content_kinds.RAR, "7z": content_kinds.SEVEN_Z}

#: How many of a pack's files with the wrong extension the page names: one
#: library's Back To The Forest holds 2,174, and the press renames every
#: one the page counts.
_WRONG_SHOWN_PER_PACK = 10


def context(sr: StepRequest, state: FolderState) -> Found:
    """The three lists, the one button, and its look's time: the later of
    the look's last whole read and the library's last index."""
    conn, library = sr.conn, sr.library
    listing = lost_extensions(conn, library) if not state.unavailable else None
    wrong_listing = wrong_extensions.listed(conn, library) if listing is not None else None
    dated = future_dates.listed(conn, library) if listing is not None else None
    unread = wrong_extensions.to_read(conn, library) if listing is not None else 0
    line = cleanup.extensions_line(listing, wrong_listing, dated) if listing is not None else None
    read = listing is not None and not unread
    return Found(
        cleanup.extensions_looked_at(conn, sr.config.config_path, library) if read else None,
        line,
        {
            "listing": listing,
            "wrong_listing": wrong_listing,
            "dated": dated,
            "unread": unread,
            "extensions_line": line,
            "renames": bool(listing and listing.to_rename) or bool(wrong_listing and wrong_listing.to_rename),
            "removals": bool(listing and listing.to_remove) or bool(wrong_listing and wrong_listing.to_remove),
            "redates": bool(dated and dated.found),
            # Each archive's own listing, read for the step only: whether it
            # opens, and how much of it the library already holds.
            "archives": {
                (f.pack_id, f.old): look_into(conn, f.path, f.kind)
                for f in (listing.to_rename if listing is not None else ())
                if f.kind.is_archive
            }
            | {
                (w.pack_id, w.old): look_into(conn, w.path, _ARCHIVE_KINDS[w.ext])
                for w in (wrong_listing.to_rename if wrong_listing is not None else ())
                if w.ext in _ARCHIVE_KINDS
            },
            "sizes": {
                (f.pack_id, f.old): format_size_short(f.size_bytes)
                for f in (*(listing.found if listing else ()), *(wrong_listing.found if wrong_listing else ()))
            }
            | {(d.pack_id, d.relative_path): format_size_short(d.size_bytes) for d in (dated.found if dated else ())},
            "shown_per_pack": _WRONG_SHOWN_PER_PACK,
            # One press for the three lists, held to them.
            "fingerprint": (
                wrong_extensions.fingerprint_of(listing, wrong_listing, dated) if listing is not None else ""
            ),
            "button": wrong_extensions.button_of(listing, wrong_listing, dated) if listing is not None else "",
        },
        note=cleanup.extensions_unread(unread) if unread else None,
    )


class _ExtensionsProgress:
    """The rename's progress, in the import slot's panel shape."""

    def __init__(self, jobs: PipelineJobRunner) -> None:
        self._jobs = jobs

    def __call__(self, result: Added) -> None:
        self._jobs.update_progress(
            ProgressSnapshot(
                log_lines=(),
                total=result.total,
                completed=result.visited,
                so_far=", ".join(
                    part
                    for part in (
                        f"{len(result.dates.files):,} given another date" if result.dates_listed else "",
                        f"{len(result.renamed) + len(result.changed):,} renamed"
                        if result.total > result.dates_listed
                        else "",
                        f"{len(result.removed):,} removed" if result.removed else "",
                    )
                    if part
                )
                + " so far",
                rate_note=None,
            )
        )


class _ExtensionsLookProgress:
    """The look's progress, in the import slot's panel shape."""

    def __init__(self, jobs: PipelineJobRunner) -> None:
        self._jobs = jobs

    def __call__(self, result: wrong_extensions.Read) -> None:
        self._jobs.update_progress(
            ProgressSnapshot(
                log_lines=(),
                total=result.total,
                completed=result.visited,
                so_far=f"{result.wrong:,} with the wrong extension so far",
                rate_note=None,
            )
        )


def look(sr: StepRequest) -> Job:
    """Read the start of each of the library's files not yet looked at for
    its extension."""
    config, library, jobs, lock = sr.config, sr.library, sr.import_jobs, sr.lock
    return Job(
        work=lambda cancel: wrong_extensions.look_for_wrong_extensions(
            config,
            library.id,
            cancel=cancel,
            on_progress=_ExtensionsLookProgress(jobs),
            hold=lambda: lock.held_by(lib_lock.READ_AGAIN, library.id),
        ),
    )


def act(sr: StepRequest, fingerprint: str) -> Job:
    """Correct what the step showed - its three lists, as its one press
    showed them."""
    config, library, jobs, who = sr.config, sr.library, sr.import_jobs, sr.who
    return Job(
        work=lambda cancel: wrong_extensions.correct_them(
            config, library.id, fingerprint, who=who, cancel=cancel, on_progress=_ExtensionsProgress(jobs)
        ),
    )


PAGE = StepPage(
    cleanup.STEP["extensions"],
    "partials/extensions_body.html",
    context,
    look,
    act,
    act_path="",
)
