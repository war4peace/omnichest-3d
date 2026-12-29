"""CLI entry point.

python -m omnichest3d precheck   [--format text|json] [--out FILE]
python -m omnichest3d run        [--format text|json] [--out FILE]
python -m omnichest3d thumbnails
python -m omnichest3d covers
python -m omnichest3d print-archive
python -m omnichest3d print-links
python -m omnichest3d print-runs
python -m omnichest3d reconcile   [--dry-run]
python -m omnichest3d cleanup    [--apply]
python -m omnichest3d status
python -m omnichest3d library
python -m omnichest3d user add <display_name> [--role admin|viewer]
python -m omnichest3d user list
python -m omnichest3d user password <display_name>
python -m omnichest3d printer add <name> fdm|resin [--area TEXT] [--rack TEXT] [--brand TEXT] [--model TEXT]
    [--purpose TEXT] [--volume-x MM] [--volume-y MM] [--volume-z MM]
python -m omnichest3d printer list
python -m omnichest3d printer set-moonraker <id> (<url> | --clear) [--key KEY] [--monitoring on|off]
python -m omnichest3d printer set-status <id> in_use|retired
python -m omnichest3d mark favorite|wishlist --user NAME (--pack-id ID | --model-id ID)
python -m omnichest3d unmark favorite|wishlist --user NAME (--pack-id ID | --model-id ID)
python -m omnichest3d set-print-technology (--pack-id ID | --model-id ID) resin|fdm|both|none
python -m omnichest3d set-printed --model-id ID successful|failed|none [--printer-id ID]
python -m omnichest3d db backup <dest>
python -m omnichest3d serve

The `user`/`printer`/`mark`/`unmark`/`set-*` commands do from a shell what the WebUI's pages do:
accounts, printers, a pack's marks, its printed status and its print technology. `library` prints
counts and a short listing. `user add` deliberately has no password option - real accounts with
passwords are only ever created through the WebUI itself (architecture.md, "Passwords and sessions"
- decided). `user password` asks for a new password for an account that exists: the way back in when
the only admin has forgotten theirs.

There is no `accept` command: `run` does both jobs itself, per unit, immediately after that unit is
categorized: it records into the library database and deletes the source from stl_dl right away.

Deleting the source archive after a successful `run` is unconditional: `run` is always the point of
no return. A run a restart or a crash cut off is tidied up by the next `run`, or by the server at
its start (execution/cut_off_run.py).
"""

from __future__ import annotations

import argparse
import getpass
import logging
import sys
from pathlib import Path

from omnichest3d import appdata, library_db, library_folders, settings, version
from omnichest3d.config import Config, ConfigError
from omnichest3d.execution import archive_tools
from omnichest3d.execution.cleanup import cleanup_library
from omnichest3d.execution.content_index import index_library
from omnichest3d.execution.library_import import intake_refusal
from omnichest3d.execution.covers import generate_missing_pack_covers
from omnichest3d.execution.print_archive import (
    describe_result,
    print_files_in_packs,
    read_print_files,
    scan_print_archive,
)
from omnichest3d.execution.print_links import describe_result as describe_links
from omnichest3d.execution.print_links import link_print_job_objects
from omnichest3d.execution.print_runs import describe_result as describe_runs
from omnichest3d.execution.print_runs import import_print_runs
from omnichest3d.execution.reconcile import changed_files_line, reconcile_library
from omnichest3d.execution.run_state import read_current_run_pointer, read_run_meta
from omnichest3d.execution.runner import PendingRunError, run_batch
from omnichest3d.execution.drawing_turn import DrawnElsewhere
from omnichest3d.execution.thumbnailing import count_missing_thumbnails, generate_missing_thumbnails
from omnichest3d.logging_setup import configure_logging
from omnichest3d.moonraker import normalize_url as normalize_moonraker_url
from omnichest3d.planning.dryrun import run_dry_run
from omnichest3d.report.render import render_json, render_run_report_json, render_run_report_text, render_text


logger = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="omnichest3d")
    sub = parser.add_subparsers(dest="command", required=True)

    dryrun_parser = sub.add_parser("precheck", help="Scan stl_dl and produce a pre-check report")
    dryrun_parser.add_argument("--format", choices=["text", "json"], default="text")
    dryrun_parser.add_argument("--out", type=str, default=None, help="Write report to this file instead of stdout")

    run_parser = sub.add_parser(
        "run",
        help=(
            "Extract/normalize/compact PLANNED units and categorize them into stl_out for real - also "
            "records into the library and deletes each unit's source, permanently, as soon as it's processed"
        ),
    )
    run_parser.add_argument("--format", choices=["text", "json"], default="text")
    run_parser.add_argument("--out", type=str, default=None, help="Write report to this file instead of stdout")

    sub.add_parser(
        "thumbnails",
        help="Find and render every model in the library with no thumbnail yet - a fully independent, "
        "library-wide background operation, safe to interrupt and resume freely; refused while the server "
        "draws thumbnails itself",
    )

    sub.add_parser(
        "covers",
        help="Render the pack-card image for every pack whose cover has been detected but not yet "
        "rendered - reconcile is what detects them; safe to run at any time and interrupt/resume freely",
    )

    sub.add_parser(
        "print-archive",
        help="Read the sliced .gcode, .gcode.3mf and .pwmx files under OMNICHEST_PRINT_ARCHIVE_PATHS and record what "
        "each one printed - read-only, skips files it has already read, safe to run at any time",
    )

    sub.add_parser(
        "print-links",
        help="Re-decide which library pack each print job printed. The scan does this already; run it "
        "again on its own after packs arrive, since a new pack can answer a job read long ago",
    )

    reconcile_parser = sub.add_parser(
        "reconcile",
        help="Make the library database match what is actually in stl_out - adopt pack folders that have "
        "no database row, and re-sync a pack whose files changed outside the tool. Never deletes a pack",
    )
    reconcile_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be adopted/re-synced without writing anything",
    )

    index_parser = sub.add_parser(
        "index",
        help="Record the size, CRC32 and SHA-256 of every file in each pack no pass has indexed yet - "
        "the content index a download is compared with. Reads stl_out; never changes it",
    )
    index_parser.add_argument(
        "--all",
        action="store_true",
        help="Visit every pack, not only the unindexed ones - reading only files whose size or "
        "modification time changed",
    )

    cleanup_parser = sub.add_parser(
        "cleanup",
        help="Tidy every pack already in the library: sweep out macOS metadata (__MACOSX/, ._forks, "
        ".DS_Store) and drag any timestamp dated after today back to a real one, keeping the "
        "database in step. Reports without changing anything unless --apply",
    )
    # The flag runs the opposite way round to `reconcile --dry-run`, and
    # deliberately: reconcile cannot destroy anything, so its safe mode
    # is opt-in. This deletes inside stl_out - the permanent library -
    # so its safe mode is the default and acting is the explicit choice.
    cleanup_parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually remove what the report lists. Without it, nothing is written",
    )

    sub.add_parser("status", help="Show the current run pointer and its status")

    sub.add_parser("library", help="Show pack/model counts and a short listing from the library database")

    user_parser = sub.add_parser("user", help="Manage accounts")
    user_sub = user_parser.add_subparsers(dest="user_command", required=True)
    user_add_parser = user_sub.add_parser("add", help="Add a user")
    user_add_parser.add_argument("display_name")
    user_add_parser.add_argument("--role", choices=["admin", "viewer"], default="viewer")
    user_sub.add_parser("list", help="List users")
    user_password_parser = user_sub.add_parser("password", help="Set a new password for an account, asked for twice")
    # Several words are one name: a console is where quotation marks are forgotten.
    user_password_parser.add_argument("display_name", nargs="+")

    printer_parser = sub.add_parser("printer", help="Manage the printers table")
    printer_sub = printer_parser.add_subparsers(dest="printer_command", required=True)
    printer_add_parser = printer_sub.add_parser("add", help="Add a printer")
    printer_add_parser.add_argument("name")
    printer_add_parser.add_argument("printer_type", choices=list(library_db.PRINTER_TYPES))
    printer_add_parser.add_argument("--volume-x", type=float, default=None, dest="volume_x_mm")
    printer_add_parser.add_argument("--volume-y", type=float, default=None, dest="volume_y_mm")
    printer_add_parser.add_argument("--volume-z", type=float, default=None, dest="volume_z_mm")
    printer_add_parser.add_argument("--area", default=None, help="The area or room it stands in")
    printer_add_parser.add_argument("--rack", default=library_db.FIRST_RACK, help="The rack it is in (%(default)s)")
    printer_add_parser.add_argument("--brand", default=None)
    printer_add_parser.add_argument("--model", default=None)
    printer_add_parser.add_argument("--purpose", default=None)
    printer_sub.add_parser("list", help="List printers")
    set_moonraker_parser = printer_sub.add_parser(
        "set-moonraker",
        help="Point a printer at its Moonraker - the address Mainsail opens at works, as does port 7125",
    )
    set_moonraker_parser.add_argument("printer_id", type=int)
    set_moonraker_target = set_moonraker_parser.add_mutually_exclusive_group(required=True)
    set_moonraker_target.add_argument("url", nargs="?", default=None)
    set_moonraker_target.add_argument("--clear", action="store_true", help="Forget the address")
    set_moonraker_parser.add_argument(
        "--key", default=None, help="Moonraker API key, only if its [authorization] asks for one"
    )
    set_moonraker_parser.add_argument(
        "--monitoring", choices=["on", "off"], default="on", help="Whether the live status panel polls it"
    )
    set_status_parser = printer_sub.add_parser(
        "set-status", help="in_use, or retired: never contacted, its prints kept"
    )
    set_status_parser.add_argument("printer_id", type=int)
    set_status_parser.add_argument("status", choices=list(library_db.PRINTER_STATUSES))

    sub.add_parser(
        "print-runs",
        help="Import the Moonraker job history of every printer in use and link each run to the print archive",
    )

    def _add_pack_or_model_target(p: argparse.ArgumentParser) -> None:
        group = p.add_mutually_exclusive_group(required=True)
        group.add_argument("--pack-id", type=int, default=None)
        group.add_argument("--model-id", type=int, default=None)

    mark_parser = sub.add_parser("mark", help="Add a favorite/wishlist mark for a user")
    mark_parser.add_argument("kind", choices=["favorite", "wishlist"])
    mark_parser.add_argument("--user", required=True, dest="user_name")
    _add_pack_or_model_target(mark_parser)

    unmark_parser = sub.add_parser("unmark", help="Remove a favorite/wishlist mark for a user")
    unmark_parser.add_argument("kind", choices=["favorite", "wishlist"])
    unmark_parser.add_argument("--user", required=True, dest="user_name")
    _add_pack_or_model_target(unmark_parser)

    tech_parser = sub.add_parser("set-print-technology", help="Set/clear print technology on a pack or model")
    tech_parser.add_argument("value", choices=["resin", "fdm", "both", "none"])
    _add_pack_or_model_target(tech_parser)

    printed_parser = sub.add_parser("set-printed", help="Set a model's printed status")
    printed_parser.add_argument("value", choices=["successful", "failed", "none"])
    printed_parser.add_argument("--model-id", type=int, required=True)
    printed_parser.add_argument("--printer-id", type=int, default=None)

    db_parser = sub.add_parser("db", help="Maintenance on the library database itself")
    db_sub = db_parser.add_subparsers(dest="db_command", required=True)
    db_backup_parser = db_sub.add_parser(
        "backup", help="Write a consistent single-file backup of the database"
    )
    db_backup_parser.add_argument("dest", help="Path to write the backup to (must not exist)")

    sub.add_parser("serve", help="Start the WebUI server")

    return parser


def _write_or_print(rendered: str, out: str | None) -> None:
    if out:
        with open(out, "w") as f:
            f.write(rendered + "\n")
    else:
        print(rendered)


def _hint_at_pending_thumbnails(config: Config, extracted_count: int) -> None:
    """What a finished `run` says about the rendering it did not do.

    The WebUI hands this work straight to its thumbnail slot; the CLI has
    no slot to hand it to, and a run that blocked for hours rendering
    would be the wrong answer anyway - a run should finish when its files
    are filed. So it says what is pending, and stops.

    To **stderr**, not stdout: the report is this command's output, and
    `run --format json | jq` has to keep working. Advice belongs on the
    other stream.
    """
    if not extracted_count:
        return
    missing = count_missing_thumbnails(config)
    if not missing:
        return
    pending = f"{missing} model needs" if missing == 1 else f"{missing} models need"
    print(
        f"{pending} a thumbnail. Run `omnichest3d thumbnails` to render them.",
        file=sys.stderr,
    )


def _read_the_run_s_print_files(config: Config, report) -> None:
    """The print files in the packs a run filed, read, where the print
    archive holds them: the WebUI hands them to the print archive's slot,
    and with no slot here they are read before the command ends, which is
    quick where the thumbnails' rendering is not. To stderr, as the
    thumbnails' hint, so the report stays this command's output."""
    try:
        files, unlistable = print_files_in_packs(config, report.filed_folders())
        if not files:
            return
        result = read_print_files(config, files, unlistable=unlistable)
    except Exception as e:  # noqa: BLE001 - the run's packs are filed; its report stands
        print(
            f"The print files of the new packs were not read ({e}); `omnichest3d print-archive` reads them.",
            file=sys.stderr,
        )
        return
    print("The print files of the new packs:", file=sys.stderr)
    for line in describe_result(result):
        print(f"  {line}", file=sys.stderr)


def _hint_at_the_run_command() -> None:
    """The CLI half of the pending-run refusal.

    The message itself names the Run… BUTTON, because the WebUI shows it
    verbatim in the job panel and that is where nearly everyone reads it.
    Nobody at a terminal has a button, so the command goes here - the
    same split _hint_at_pending_thumbnails already makes, and to stderr
    for the same reason.
    """
    print("From the command line, Run… is `omnichest3d run`.", file=sys.stderr)


def _set_password(config: Config, display_name: str) -> int:
    """`user password NAME`: a new password for an account, for the only
    admin who has forgotten theirs. What an admin's reset on Admin /
    Users does, without an admin: the rules for a new password are the
    page's, and every browser signed in with the account is signed out.

    The password is asked for, never an argument: a shell keeps what was
    typed in its history, and `ps` shows it. A database that is not there
    is said, not made: a command run without the server's own settings
    would otherwise make an empty one and find no account in it."""
    from omnichest3d.webui.auth import hash_password, new_password_problem

    if not library_db.db_path(config.database_path).is_file():
        print(f"error: there is no database in {config.database_path}", file=sys.stderr)
        return 1
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        account = library_db.get_user_by_display_name(conn, display_name)
        if account is None:
            print(f"error: there is no account named {display_name!r}", file=sys.stderr)
            names = [user["display_name"] for user in library_db.list_users(conn)]
            if names:
                print(f"  The accounts are: {', '.join(names)}", file=sys.stderr)
            return 1
        name = account["display_name"]
        if not sys.stdin.isatty():
            print(
                "error: the password can be typed only in a terminal; with Docker, use `docker exec -it`",
                file=sys.stderr,
            )
            return 1
        try:
            password = getpass.getpass(f"New password for {name}: ")
            confirm_password = getpass.getpass("The same password again: ")
        except (EOFError, KeyboardInterrupt):
            print("\nThe password was not changed.", file=sys.stderr)
            return 1
        problem = new_password_problem(password, confirm_password)
        if problem is not None:
            print(f"error: {problem} The password was not changed.", file=sys.stderr)
            return 1
        library_db.set_user_password_hash(conn, account["id"], hash_password(password))
        library_db.delete_other_sessions(conn, account["id"])
        print(f"The password for {name} was changed. Every browser signed in with this account was signed out.")
        if account["status"] != "active":
            print("This account is disabled. Until an admin enables the account, nobody can sign in with it.")
    finally:
        conn.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        config = Config.from_env()
    except ConfigError as e:
        # Before logging is configured, and before anything runs: a misspelt
        # OMNICHEST_* name would otherwise have meant the real library.
        print(f"omnichest3d: {e}", file=sys.stderr)
        return 2
    # And before anything opens the database: a database folder named
    # without the move would be made anew, empty.
    left_behind = appdata.database_left_behind(config)
    if left_behind is not None:
        print(f"omnichest3d: {left_behind}", file=sys.stderr)
        return 2
    # The log FILE is `serve`'s alone: one process owns it, so a CLI
    # command run in a terminal beside a live server cannot rotate that
    # server's log out from under it - and a person who typed a command
    # wants its output where they typed it.
    configure_logging(
        config.log_level,
        config.log_file if args.command == "serve" else None,
        also_stderr=config.log_to_stderr,
    )
    if args.command == "user" and args.user_command == "password":
        # Before the libraries are recorded: it needs none of them, and
        # must not make a database where there is none.
        return _set_password(config, " ".join(args.display_name))
    if args.command not in ("serve", "db"):
        # The libraries OMNICHEST_STL_OUT_PATH names, as rows, before a command
        # reads or writes a pack (omnichest3d/library_folders.py). Not for
        # `serve`, whose startup does it, nor `db`: a backup must not be
        # the thing that writes the file it copies.
        conn = library_db.connect(config.database_path)
        try:
            library_db.initialize_schema(conn)
            library_folders.sync(conn, config)
        finally:
            conn.close()

    if args.command in ("precheck", "run"):
        # The WebUI's rule, here too: not while the library's content
        # index is unfinished.
        conn = library_db.connect(config.database_path)
        try:
            library_db.initialize_schema(conn)
            refusal = intake_refusal(conn, config)
        finally:
            conn.close()
        if refusal is not None:
            print(f"error: {refusal}", file=sys.stderr)
            print(
                "  Open the WebUI's Libraries page, or run `omnichest3d index` to index every pack.",
                file=sys.stderr,
            )
            return 1

    if args.command == "precheck":
        report = run_dry_run(config)
        rendered = render_json(report) if args.format == "json" else render_text(report)
        _write_or_print(rendered, args.out)
        return 0

    if args.command == "run":
        try:
            report = run_batch(config)
        except PendingRunError as e:
            print(f"error: {e}", file=sys.stderr)
            _hint_at_the_run_command()
            return 1
        rendered = render_run_report_json(report) if args.format == "json" else render_run_report_text(report)
        _write_or_print(rendered, args.out)
        _hint_at_pending_thumbnails(config, report.summary.extracted_count)
        _read_the_run_s_print_files(config, report)
        return 0

    if args.command == "thumbnails":
        try:
            result = generate_missing_thumbnails(config, from_terminal=True)
        except DrawnElsewhere as e:
            print(f"error: {e} Run this again once it has finished.", file=sys.stderr)
            return 1
        print(
            f"Thumbnail backfill {'stopped' if result.dropped else 'complete'}. "
            f"Rendered {result.rendered_count} thumbnail(s) across {result.processed_models} model(s)."
        )
        if result.skipped_count:
            # The reason is in thumbnail_failures. The line names the
            # SUBJECT too, because "328 not a model" names a reason and
            # no subject, and reads as an error report. Same three
            # buckets the WebUI panel shows.
            print(f"\n{result.skipped_count} model(s) produced no thumbnail:")
            for bucket in result.skip_buckets():
                print(f"  {bucket.title}")
                for line in bucket.lines:
                    print(f"    {line}")
            print("  Every one is attempted again next time; the WebUI lists them per file.")
        access = result.access.summary("the thumbnail backfill")
        if access is not None:
            print(access)
        for sentence in result.away:
            print(f"{sentence} Run it again once the library is back.")
        return 1 if result.dropped else 0

    if args.command == "covers":
        result = generate_missing_pack_covers(config)
        print(
            f"Cover backfill complete. "
            f"Rendered {result.rendered} cover(s) across {result.processed} pack(s)."
        )
        if result.skipped_count:
            print(f"{result.skipped_count} pack(s) produced nothing: {result.describe_skips()}.")
        access = result.access.summary("the cover backfill")
        if access is not None:
            print(access)
        if not result.processed:
            print("Nothing was waiting to be rendered - `reconcile` is what detects a pack's cover.")
        return 0

    if args.command == "print-archive":
        result = scan_print_archive(config)
        for line in describe_result(result):
            print(line)
        for path, why in sorted(result.unreadable.items()):
            print(f"  unreadable: {path} - {why}")
        return 0

    if args.command == "print-links":
        result = link_print_job_objects(config)
        for line in describe_links(result):
            print(line)
        return 0

    if args.command == "print-runs":
        for line in describe_runs(import_print_runs(config)):
            print(line)
        return 0

    if args.command == "reconcile":
        result = reconcile_library(config, dry_run=args.dry_run)
        prefix = "[dry run] would have " if args.dry_run else ""
        print(f"Reconcile complete ({result.run_id}).")
        print(f"  {prefix}adopted:  {len(result.adopted)} pack(s), {result.adopted_models} model(s)")
        print(f"  {prefix}carried:  {len(result.moved)} pack(s) moved by hand")
        if result.folders_carried:
            print(f"  {prefix}carried:  {len(result.folders_carried)} folder(s) moved out of a pack by hand")
        if result.folders_carried_in:
            print(f"  {prefix}carried:  {len(result.folders_carried_in)} folder(s) moved into another pack by hand")
        moved_inside = f"{result.models_moved} moved inside their pack, " if result.models_moved else ""
        print(
            f"  {prefix}re-synced: {len(result.resynced)} pack(s) "
            f"(+{result.models_added} / -{result.models_removed} / ~{result.models_resized} model rows, "
            f"{moved_inside}{len(result.renamed)} renamed)"
        )
        if result.models_resized:
            print(f"  {prefix}{changed_files_line(result.models_resized)}")
        covers_found = sum(result.covers_by_source.values())
        if covers_found:
            by_source = ", ".join(f"{count} {source}" for source, count in sorted(result.covers_by_source.items()))
            print(f"  {prefix}covers:    {covers_found} recorded ({by_source})")
        if result.covers_swept:
            print(f"  swept:     {result.covers_swept} cover(s) shared with another pack, so kept by neither")
        print(f"  unchanged: {result.unchanged} pack(s)")
        print(f"  skipped:   {len(result.skipped)}")
        for label, items in (
            ("moved", result.moved),
            ("moved out of a pack", result.folders_carried),
            ("moved into another pack", result.folders_carried_in),
            ("not carried", result.moves_unclear),
            ("not walked", result.unavailable),
            ("conflict", result.conflicts),
            ("failed", result.failures),
            ("recorded but missing on disk", result.missing_on_disk),
        ):
            for item in items:
                print(f"  {label}: {item}")
        if result.missing_on_disk:
            print("  a pack missing on disk keeps its row until it is forgotten on the WebUI's Libraries page")
        access = result.access.summary("the library")
        if access is not None:
            print(f"  {access}")
        if result.resin_detected:
            print(f"  auto-detected as resin: {len(result.resin_detected)} pack(s)")
        if result.index_files_read or result.index_rows_removed or result.index_rows_moved:
            print(
                f"  index:     {result.index_files_read} changed file(s) read again, "
                f"{result.index_rows_removed} row(s) removed, {result.index_rows_moved} moved inside their pack"
            )
        if not args.dry_run and result.adopted:
            # Every pack adopted by this pass shares one run_id, so this
            # is an exact, complete rollback for the whole pass.
            print(f"\nTo undo just this pass: DELETE FROM packs WHERE run_id = '{result.run_id}';")
        return 0

    if args.command == "index":
        try:
            result = index_library(config, every_pack=args.all)
        except library_folders.LibraryUnavailable as e:
            # Never a finished pass over a library that is not there: a
            # finished index is what opens intake.
            print(f"error: a library is not there, so nothing was indexed - {e}", file=sys.stderr)
            return 1
        seconds = max(result.elapsed_seconds, 1e-9)
        print(f"Content index: {result.packs_indexed} pack(s) indexed in {result.elapsed_seconds:.0f} s.")
        print(
            f"  read:      {result.files_hashed} file(s), {result.bytes_read / 1e9:.2f} GB "
            f"at {result.bytes_read / 1e6 / seconds:.0f} MB/s"
        )
        print(f"  unchanged: {result.files_unchanged} file(s), not read again")
        if result.rows_removed:
            print(f"  removed:   {result.rows_removed} row(s) for files no longer there")
        if result.changed_while_reading:
            print(f"  changed while being read, left for the next pass: {result.changed_while_reading}")
        for label, items in (("skipped", result.skipped), ("failed", result.failures)):
            for item in items:
                print(f"  {label}: {item}")
        access = result.access.summary("the library")
        if access is not None:
            print(f"  {access}")
        if result.stopped:
            print("  stopped before the end - run it again to carry on where it left off")
        conn = library_db.connect(config.database_path)
        try:
            coverage = library_db.content_index_coverage(conn)
        finally:
            conn.close()
        print(
            f"The index covers {coverage.indexed_packs} of {coverage.packs} pack(s): "
            f"{coverage.files} file(s), {coverage.bytes / 1e9:.2f} GB."
        )
        return 0

    if args.command == "cleanup":
        result = cleanup_library(config, dry_run=not args.apply)
        suffix = "" if args.apply else "  [dry run - nothing was written]"
        verb = "removed" if args.apply else "would remove"
        print(f"Cleanup complete ({result.run_id}).{suffix}")
        print(f"  packs swept:  {result.packs_scanned}")
        print(
            f"  {verb}:  {result.files_removed} file(s), {result.dirs_removed} director(y/ies), "
            f"{result.bytes_removed:,} bytes ({result.bytes_removed / (1024 * 1024):.1f} MiB) "
            f"from {len(result.cleaned)} pack(s)"
        )
        if not args.apply and result.cleaned:
            # See macos_metadata.strip_macos_metadata: a dry run cannot
            # predict the parent directories the real sweep then finds
            # empty, so saying so is more honest than printing a number
            # that will come out higher.
            print("  (the directory count is a floor - a real sweep also removes what it leaves empty)")
        if result.retimed:
            print(
                f"  {'corrected' if args.apply else 'would correct'}: {result.timestamps_corrected} "
                f"future timestamp(s) across {len(result.retimed)} pack(s)"
            )
        if result.model_rows_removed:
            print(f"  model rows:   {result.model_rows_removed} removed (recorded before macOS metadata was filtered)")
        print(f"  already clean: {result.unchanged} pack(s)")
        print(f"  skipped:      {len(result.skipped)}")
        if result.not_yet_adopted:
            # A count, not a list. Against a library that has never been
            # reconciled this is every pack the sweep touched, and 608
            # identical lines bury the seven that matter below.
            print(
                f"  not in the database yet: {len(result.not_yet_adopted)} of them "
                f"- reconcile will adopt the swept tree"
            )
        for name in result.left_empty:
            print(f"  {'left' if args.apply else 'would leave'} empty (held nothing else): {name}")
        for line in result.libraries_not_cleaned:
            print(f"  not cleaned: {line}")
        for failure in result.failures:
            print(f"  failed: {failure}")
        access = result.access.summary("the library")
        if access is not None:
            print(f"  {access}")
        for name, stamps in result.retimed:
            today = f" ({stamps.today} to today: the share lets only their owner choose a date)" if stamps.today else ""
            dated = f"{stamps.entries_corrected} entry/entries dated ahead, set to {stamps.corrected_to}"
            print(f"  {name}: {dated}{today}")
        for name, stripped in result.cleaned:
            print(
                f"  {name}: {stripped.files_removed} file(s), {stripped.dirs_removed} director(y/ies), "
                f"{stripped.bytes_removed:,} bytes"
            )
        return 0

    if args.command == "status":
        pointer = read_current_run_pointer(config.config_path)
        if pointer is None:
            print("no run has been started yet")
            return 0
        meta = read_run_meta(config.config_path, pointer)
        status = meta.status if meta else "unknown (metadata missing)"
        print(f"current run: {pointer}")
        print(f"status: {status}")
        return 0

    if args.command == "library":
        conn = library_db.connect(config.database_path)
        try:
            library_db.initialize_schema(conn)
            packs = library_db.list_packs(conn)
            print(f"packs: {len(packs)}")
            # One aggregate for the whole library rather than two queries
            # per pack. This listing is unpaged, so it was the worst
            # instance of that shape: it materialised all 9,876 model rows
            # of one library to print 246 counts.
            stats = library_db.pack_list_stats(conn, [pack["id"] for pack in packs])
            thumbnailed = library_db.thumbnail_counts_by_pack(conn)
            for pack in packs:
                counts = stats[pack["id"]]
                print(
                    f"  [{pack['id']}] {pack['display_name']} "
                    f"({counts['model_count']} model(s), "
                    f"{thumbnailed.get(pack['id'], 0)}/{counts['model_count']} thumbnailed, "
                    f"print_technology={pack['print_technology']}, accepted_at={pack['accepted_at']})"
                )
        finally:
            conn.close()
        return 0

    if args.command == "user":
        conn = library_db.connect(config.database_path)
        try:
            library_db.initialize_schema(conn)
            if args.user_command == "add":
                user_id = library_db.add_user(conn, args.display_name, role=args.role)
                print(f"added user [{user_id}] {args.display_name} ({args.role})")
            elif args.user_command == "list":
                for user in library_db.list_users(conn):
                    print(f"  [{user['id']}] {user['display_name']} ({user['role']})")
        finally:
            conn.close()
        return 0

    if args.command == "printer":
        conn = library_db.connect(config.database_path)
        try:
            library_db.initialize_schema(conn)
            if args.printer_command == "add":
                # The ones Admin → Settings ticks, as on the page.
                ticked = settings.saved_or_default(conn, settings.PRINTER_TECHNOLOGIES)
                if args.printer_type not in ticked:
                    print(
                        f"error: {args.printer_type} is not checked on Admin → Settings; "
                        f"checked: {', '.join(ticked)}",
                        file=sys.stderr,
                    )
                    return 1
                printer_id = library_db.add_printer(
                    conn,
                    args.name,
                    args.printer_type,
                    volume_x_mm=args.volume_x_mm,
                    volume_y_mm=args.volume_y_mm,
                    volume_z_mm=args.volume_z_mm,
                    area=args.area or None,
                    rack=args.rack or library_db.FIRST_RACK,
                    brand=args.brand or None,
                    model=args.model or None,
                    purpose=args.purpose or None,
                )
                print(f"added printer [{printer_id}] {args.name} ({args.printer_type})")
            elif args.printer_command == "list":
                for printer in library_db.list_printers(conn):
                    print(
                        f"  [{printer['id']}] {printer['name']} ({printer['printer_type']}) "
                        f"volume={printer['volume_x_mm']}x{printer['volume_y_mm']}x{printer['volume_z_mm']}mm "
                        f"area={printer['area']} rack={printer['rack']} status={printer['status']}"
                    )
                    if printer["moonraker_url"]:
                        print(
                            f"      moonraker={printer['moonraker_url']} "
                            f"monitoring={'on' if printer['monitoring_enabled'] else 'off'} "
                            f"last_seen={printer['last_seen_at'] or 'never'} "
                            f"runs={library_db.count_print_runs(conn, printer['id'])}"
                        )
            elif library_db.get_printer(conn, args.printer_id) is None:
                print(f"error: no printer [{args.printer_id}]; see `printer list`", file=sys.stderr)
                return 1
            elif args.printer_command == "set-moonraker":
                if args.clear:
                    url = None
                else:
                    try:
                        url = normalize_moonraker_url(args.url)
                    except ValueError as e:
                        print(f"error: {e}", file=sys.stderr)
                        return 1
                library_db.set_printer_moonraker(
                    conn, args.printer_id, url=url, api_key=args.key, monitoring_enabled=args.monitoring == "on"
                )
                print(f"printer [{args.printer_id}] moonraker = {url or '(none)'}")
            elif args.printer_command == "set-status":
                library_db.set_printer_status(conn, args.printer_id, args.status)
                print(f"printer [{args.printer_id}] status = {args.status}")
        finally:
            conn.close()
        return 0

    if args.command in ("mark", "unmark"):
        conn = library_db.connect(config.database_path)
        try:
            library_db.initialize_schema(conn)
            user_id = library_db.get_user_id_by_name(conn, args.user_name)
            if user_id is None:
                print(f"error: no such user {args.user_name!r}; add them first with `user add`", file=sys.stderr)
                return 1
            fn = library_db.add_mark if args.command == "mark" else library_db.remove_mark
            fn(conn, user_id, args.kind, pack_id=args.pack_id, model_id=args.model_id)
            print(f"{'marked' if args.command == 'mark' else 'unmarked'} {args.kind} for {args.user_name}")
        finally:
            conn.close()
        return 0

    if args.command == "set-print-technology":
        value = None if args.value == "none" else args.value
        conn = library_db.connect(config.database_path)
        try:
            library_db.initialize_schema(conn)
            if args.pack_id is not None:
                library_db.set_pack_print_technology(conn, args.pack_id, value)
                print(f"pack [{args.pack_id}] print_technology = {value}")
            else:
                library_db.set_model_print_technology(conn, args.model_id, value)
                print(f"model [{args.model_id}] print_technology = {value}")
        finally:
            conn.close()
        return 0

    if args.command == "set-printed":
        conn = library_db.connect(config.database_path)
        try:
            library_db.initialize_schema(conn)
            library_db.set_model_printed_status(conn, args.model_id, args.value, printer_id=args.printer_id)
            print(f"model [{args.model_id}] printed_status = {args.value} (printer_id={args.printer_id})")
        finally:
            conn.close()
        return 0

    if args.command == "db" and args.db_command == "backup":
        conn = library_db.connect(config.database_path)
        try:
            # No initialize_schema: backing up must not be the thing that
            # migrates the file it is about to copy.
            dest = library_db.backup_to(conn, Path(args.dest))
        except FileExistsError as e:
            print(str(e), file=sys.stderr)
            return 1
        finally:
            conn.close()
        print(f"backed up to {dest} ({dest.stat().st_size:,} bytes)")
        # Written among the kept copies, it is one of them: the oldest
        # beyond Admin -> Database's number go. Anywhere else it is the
        # person's own, and nothing is touched.
        backups = config.backup_path.resolve()
        if backups in (dest.resolve().parent, dest.resolve().parent.parent):
            pruned = appdata.prune_copies(config, written=dest)
            for copy in pruned.removed:
                print(f"removed the older backup {copy.path} ({copy.size_bytes:,} bytes)")
        return 0

    if args.command == "serve":
        logger.info("OmniChest 3D %s starts", version.shown())
        # Said once, loudly, at the start: without `unrar` - the non-free
        # one, since unrar-free cannot read RAR5 - every RAR in stl_dl is
        # held. The top bar's warning says so too
        # (webui/warning_watch.py), and the pre-check's own message why.
        for tool in archive_tools.missing_tools():
            logger.error(
                "%s is not installed: archives it reads cannot be listed or extracted, "
                "and every one of them will be held by the pre-check",
                tool,
            )
        # Imported here, not at module top, so every other CLI command
        # doesn't pay FastAPI/uvicorn's import cost just because `serve`
        # exists in this file; forms brings uvicorn.
        from omnichest3d.webui import forms
        from omnichest3d.webui.app import create_app

        app = create_app(config)
        # log_config=None there, deliberately. Uvicorn's default installs its
        # own dictConfig, whose access formatter prints a level and the request
        # and no time at all - 11,500 of server.log's 15,927 lines could not
        # say when they happened. With None it configures no logging and only
        # sets levels, so uvicorn.error and uvicorn.access propagate to the
        # root handler configure_logging installed and come out in the same
        # format as every other line, inside the same rotation. The cost is
        # uvicorn's colours and the " OK" after the status code.
        #
        # uvicorn.Server rather than uvicorn.run, only so the app can see
        # the server's should_exit flag: a helper's long poll (webui/
        # relay.py) checks it every second and answers at once, where it
        # would otherwise hold a stop up for its whole wait - uvicorn waits
        # for in-flight requests with no timeout. The two lines after
        # run() are what uvicorn.run itself does around it: its signal
        # capture re-raises Ctrl-C once the server has stopped, and exit
        # code 3 means the server never started (the port was taken).
        from omnichest3d.webui import activity
        from omnichest3d.webui.routes_admin_system import stop_like_a_restart

        # The jobs run in threads of their own, which the server's stop
        # does not reach: a stop is handled as a restart, inside the
        # server's own shutdown, since uvicorn ends it by raising the
        # signal again once it has stopped.
        server = forms.Server(
            forms.server_config(app, config.webui_port),
            at_stop=lambda: stop_like_a_restart(
                {slot: getattr(app.state, attribute) for slot, attribute in activity.SLOTS}
            ),
        )
        app.state.stopping = lambda: server.should_exit
        try:
            server.run()
        except KeyboardInterrupt:
            pass
        return 0 if server.started else 3

    return 1


if __name__ == "__main__":
    sys.exit(main())
