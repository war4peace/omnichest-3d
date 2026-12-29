"""The print archive scan on the Prints page.

An admin sees the scan's button on the page's heading row, beside its (?), and the scan's
panel under the totals line while it runs and after, drawn as the Prepare tab's line
(`_macros.html`'s job_line). The page draws the panel with its first load, and the panel's
poll (`/admin/print-archive/scan/status`) draws it again; both take what they show from
`context`, so the two cannot differ.

The button says *Scan for prints* while the page lists no print, and *Refresh print
archive* once it lists one: the list is the record that a scan was made, so nothing new is
stored.

The scan's slot runs a second job: a run's reading of the print files in the packs it filed
(RUN_READ). It draws the same line, which says what it reads while it runs, and its
(i) counts the files found in the new packs.
"""

from __future__ import annotations

import sqlite3

from omnichest3d import library_folders, print_folders
from omnichest3d.config import Config
from omnichest3d.execution.print_archive import PrintArchiveResult, describe_attention
from omnichest3d.webui.import_tabs import summary_tooltip
from omnichest3d.webui.pipeline_jobs import PipelineJobRunner

#: The page the scan is pressed on, and returns to.
PAGE = "/prints"

#: The panel's ids, the Stop route's slot and the busy notice's.
KEY = "print-archive"

#: The slot's job that reads the print files of the packs a run filed
#: (routes_admin_jobs.hand_print_files_on), beside the scan's.
SCAN = "print_archive_scan"
RUN_READ = "print_archive_update"


def listed(conn: sqlite3.Connection) -> bool:
    """Whether the Prints page lists a print."""
    return conn.execute("SELECT EXISTS (SELECT 1 FROM print_jobs)").fetchone()[0] == 1


def summary_html(result: PrintArchiveResult, *, of_a_run: bool = False) -> str:
    """The Summary behind the (i) on the scan's line, as a table: what
    `describe_result` counts, one row each. A row that counts something
    only some scans have is left out at zero, as the Run tab's *Not
    reached* is. `of_a_run` for a run's reading, whose files were found
    in the packs it filed."""
    links = result.links
    rows = [
        ("In the new packs" if of_a_run else "Found", f"{result.found:,}"),
        ("Read", f"{result.read:,}"),
        ("Unchanged", f"{result.unchanged:,}"),
        ("With a preview", f"{result.previews:,}"),
    ]
    if result.removed:
        rows.append(("Removed, file missing", f"{result.removed:,}"))
    if result.unreadable:
        rows.append(("Could not be read", f"{result.unreadable_count:,}"))
    if links.considered:
        rows.append(("Plate objects linked", f"{links.linked:,} of {links.considered:,}"))
    if links.ambiguous:
        rows.append(("Could be several packs", f"{links.ambiguous:,}"))
    if links.unmatched:
        rows.append(("Match nothing", f"{links.unmatched:,}"))
    if result.prints_found:
        rows.append(("Recorded prints linked", f"{result.prints_found:,}"))
    cells = "".join(f"<tr><th>{label}</th><td>{value}</td></tr>" for label, value in rows)
    return f'<table class="report-table report-table-kv pipeline-summary-table"><tbody>{cells}</tbody></table>'


def _ended_result(jobs: PipelineJobRunner) -> PrintArchiveResult | None:
    """The result of the scan in the slot, once it has ended with one: a
    stopped scan keeps what it read, and a failed one has none."""
    job = jobs.current
    if job is None or job.status not in ("succeeded", "cancelled"):
        return None
    return job.payload if isinstance(job.payload, PrintArchiveResult) else None


def changed_the_list(jobs: PipelineJobRunner) -> bool:
    """Whether the scan that just ended read or removed a print, so the
    page under its panel lists something else now."""
    result = _ended_result(jobs)
    return result is not None and bool(result.read or result.removed)


def _read_from(conn: sqlite3.Connection, config: Config) -> tuple:
    named = print_folders.named(config, conn)
    if named:
        return named
    return tuple(library.path for library in library_folders.folders(conn) if library.set_aside_at is None)


def context(conn: sqlite3.Connection, config: Config, jobs: PipelineJobRunner) -> dict:
    """What the button and the panel are drawn from."""
    result = _ended_result(jobs)
    of_a_run = jobs.current is not None and jobs.current.action == RUN_READ
    return {
        "print_archive_job": jobs.current,
        "print_archive_of_a_run": of_a_run,
        "print_archive_summary": (
            summary_tooltip(KEY, summary_html(result, of_a_run=of_a_run)) if result is not None else ""
        ),
        "print_archive_attention": describe_attention(result) if result is not None else [],
        "print_archive_listed": listed(conn),
        # The print folders, or while none is listed the libraries the
        # scan reads: not one set aside (print_folders).
        "print_archive_roots": [str(root) for root in _read_from(conn, config)],
        "print_archive_is_the_library": not print_folders.named(config, conn),
    }
