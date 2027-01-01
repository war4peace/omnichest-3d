"""Admin → Settings (architecture.md, "Settings"): what an admin may want
to change while the tool runs, without an environment variable or a
restart. The settings themselves - what each is, where its value comes
from - are omnichest3d/settings.py; this is the page.

Each setting is a row that saves itself on change and answers with
itself, the rule every edit in this WebUI follows: there is no Save
button to forget, and saving one row never redraws another. Every row is
the same partial (partials/setting.html); what differs is described by
its _Row here.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from omnichest3d import appdata, database_copies, library_db, library_folders, print_folders, settings, spoolman
from omnichest3d.config import Config
from omnichest3d.webui import daily_backup, library_looks, new_library_pages, notices, spoolman_watch
from omnichest3d.webui.deps import (
    get_config,
    get_db,
    require_admin,
)
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.templating import render

router = APIRouter(route_class=FormRoute)

logger = logging.getLogger(__name__)

#: Admin -> Database (webui/routes_admin_database.py), where the rows about
#: the database's copies are.
DATABASE_PAGE = "/admin/database"


@dataclass(frozen=True)
class _Line:
    """One line for settings that belong together, each a box with its own
    short label (partials/setting_line.html)."""

    slug: str
    label: str
    #: Behind the (i) at the line's end, a paragraph each.
    help: tuple[str, ...]


@dataclass(frozen=True)
class _Row:
    #: In the URL and the element ids.
    slug: str
    setting: settings.Setting
    label: str
    #: The heading of the page section the row sits in.
    section: str
    #: What the setting does, under the box, or behind an (i) beside it
    #: with `tip`; "" for one on a `line`, which holds the help.
    help: str = ""
    #: "switch" for a checkbox, "address" for a wide box for an address,
    #: "ticks" for a checkbox for each of `choices`, "lines" for a box of
    #: several lines, "rules" for the naming rules
    #: (partials/naming_rules.html), "cleanup" and "modelless" for the
    #: clean-up steps (partials/new_library_cleanup.html), "folders" for a list of folders with an Add and a
    #: Remove… each (partials/print_folders.html, webui/routes_folders.py);
    #: otherwise a box for a number, its unit in the label.
    kind: str = "number"
    #: Whether `help` is behind an (i). It names the default itself, so
    #: the row does not say it again.
    tip: bool = False
    #: Whether the value needs a box wider than four characters, as an hour
    #: does.
    wide: bool = False
    #: The ticks' values and names, in order.
    choices: tuple[tuple[str, str], ...] = ()
    #: What the value in force comes to on this machine, or "".
    effect: Callable[[Config, Any], str] = lambda config, value: ""
    #: What it comes to among the tool's own records, said after the
    #: effect, or "".
    records: Callable[[sqlite3.Connection, Any], str] = lambda conn, value: ""
    #: The page the row is on, and where a change without JavaScript
    #: lands: Settings, or Admin -> Database for the database's own.
    page: str = "/admin/settings"
    #: Whether the row is shown on this server: the external folder's
    #: only where one is set.
    shown: Callable[[Config], bool] = lambda config: True
    #: The place, "here" or "external", whose last daily copy its (i) says
    #: too (partials/daily_said.html); "" for none.
    daily: str = ""
    #: A partial drawn under the row and inside it, so a change to the
    #: row draws it again too; "" for none.
    below: str = ""
    #: A partial drawn beside the box in place of the (i), which it draws
    #: itself; "" for none.
    beside: str = ""
    #: The slug of the row it is drawn in, by that row's `below`; "" for a
    #: row of its own.
    within: str = ""
    #: The line it shares with the rows next to it, or None. Each box still
    #: saves by itself and answers with itself alone.
    line: _Line | None = None


def _no_room_for_a_copy(config: Config, with_pictures: bool, place: str) -> str:
    """Why the next daily copy would not fit, or "" while it does: a size
    that is fine is not said."""
    try:
        return database_copies.room_for_a_copy(config, with_pictures=with_pictures, place=place).refusal() or ""
    except (OSError, database_copies.CopyRefused):
        return ""


def _daily_pictures_effect(config: Config, on: bool) -> str:
    return _no_room_for_a_copy(config, on, database_copies.HERE)


def _external_pictures_effect(config: Config, on: bool) -> str:
    external = database_copies.external_state(config)
    if external is None or not external.ok:
        return ""
    return _no_room_for_a_copy(config, on, database_copies.EXTERNAL)


def _external_copies_effect(config: Config, kept: int) -> str:
    """That the external folder has less room than its copies would
    take, or ""."""
    try:
        room = database_copies.external_kept_room(config)
    except (OSError, database_copies.CopyRefused):
        return ""
    return f"Not enough room: {room.said()}" if room is not None and room.short else ""


def _copies_effect(config: Config, kept: int) -> str:
    """That no job starts for want of room where the database lives, or ""."""
    try:
        return appdata.data_disk(config.database_path).refusal() or ""
    except OSError:
        return ""


def _technologies_kept(conn: sqlite3.Connection, ticked: tuple[str, ...]) -> str:
    """The technologies not offered that printers still have (unchecking
    one only stops offering it)."""
    counts = library_db.printers_by_type(conn)
    return " ".join(
        f"{name} is not offered, but "
        + ("1 printer still has it." if counts[kind] == 1 else f"{counts[kind]} printers still have it.")
        for kind, name in library_db.PRINTER_TYPE_NAMES.items()
        if counts.get(kind) and kind not in ticked
    )


#: What a section's heading explains behind an (i), a paragraph each. The
#: scale is Pantone's rule of thumb for Delta E, and the measure is
#: colour_difference.py's.
_SECTION_HELP = {
    "New libraries": (
        "What the tool does by itself while a library is added. A change here applies to libraries added from now "
        "on. Libraries that were added before are not affected.",
    ),
    "Color matches": (
        "The tolerances are Delta E values (CIEDE2000), the standard measure of color difference in "
        "photography and printing. It has no unit: it tells how different two colors look to the human eye.",
        "Below 1: not visible.",
        "1 to 2: barely visible, up close.",
        "2 to 10: visible at a glance.",
        "100: black compared to white.",
    ),
}


_COLOR_TOLERANCE = _Line(
    slug="color-tolerance",
    label="Color tolerance:",
    help=(
        "Same: how much a filament's color may differ from a project's color and still count as the same. 0 is an "
        "exact match. Default: 2.",
        "Close: if no filament has the same color, up to three of the nearest within this tolerance are offered. "
        "It must be higher than Same. Default: 10.",
        "Maximum allowed value for both: 100",
    ),
)

_ROWS = (
    _Row(
        slug="render-memory",
        setting=settings.RENDER_MEMORY_PERCENT,
        label="Maximum rendering RAM usage (%):",
        section="Thumbnails",
        tip=True,
        help=(
            "The percentage is of free RAM. Models that need more RAM for thumbnails or 3D view rendering are "
            "not rendered. Default: 75%."
        ),
    ),
    _Row(
        slug="render-after-run",
        setting=settings.RENDER_AFTER_RUN,
        label="Render thumbnails after a run",
        section="Thumbnails",
        kind="switch",
        tip=True,
        help=(
            "A checked box renders thumbnails automatically, in a separate process, for models added by a run. "
            "It resumes automatically after a server restart unless it had been paused before the restart."
        ),
    ),
    _Row(
        slug="download-wait",
        setting=settings.DOWNLOAD_PROBE_SECONDS,
        label="Monitor an unfinished download (seconds):",
        section="Prepare",
        tip=True,
        help=(
            "Prepare checks whether an unfinished download is still growing, and labels it “Still downloading” "
            "or “Incomplete download”. Either way, it is skipped. Default: 3 seconds."
        ),
    ),
    _Row(
        slug="video-cover",
        setting=settings.PREFER_VIDEO_COVER,
        label="Prefer video covers",
        section="Covers",
        kind="switch",
        tip=True,
        help=(
            "If a pack contains both cover images and cover videos, the pack will automatically get a video cover. "
            "This setting applies to all new packs. Qualifying existing packs get a video cover during the next "
            "library refresh. Covers chosen manually are not overridden."
        ),
    ),
    _Row(
        slug="packs-at-once",
        setting=settings.PACKS_AT_ONCE,
        label="Concurrent pack readers:",
        section="Reading a library",
        tip=True,
        help=(
            "The higher the value, the faster the process, up to the maximum resource usage (disk speed / CPU "
            "throughput). Default: 16. Maximum allowed value: 64"
        ),
    ),
    _Row(
        slug="watch-warning",
        setting=settings.WATCH_WARNING_MINUTES,
        label="Warn when a library is not monitored, after (minutes):",
        section="Reading a library",
        tip=True,
        help=(
            "The warning appears at the top of every page. If a library has too many folders to be monitored, it "
            "appears immediately. Default: 10 minutes. Maximum allowed value: 1440"
        ),
        # Only a Docker install watches.
        shown=lambda config: library_looks.looks_here(),
    ),
    _Row(
        slug="new-library-thumbnails",
        setting=settings.NEW_LIBRARY_THUMBNAILS,
        label="Draw thumbnails when a library is added",
        section="New libraries",
        kind="switch",
        tip=True,
        help=(
            "Thumbnails are drawn in the background, once the library is ready. If this box is not checked, "
            "thumbnails can be started later on the Libraries page."
        ),
    ),
    _Row(
        slug="new-library-monitored",
        setting=settings.NEW_LIBRARY_MONITORED,
        label="Monitor new libraries for changes",
        section="New libraries",
        kind="switch",
        tip=True,
        help=(
            "When packs are added, moved or deleted outside this tool, the tool notices the change and updates the "
            "library about a minute later. Monitoring never changes your files. A library on another machine cannot "
            "be monitored, because that machine cannot report changes."
        ),
        # Only a Docker install monitors.
        shown=lambda config: library_looks.looks_here(),
    ),
    _Row(
        slug="new-library-rename",
        setting=settings.NEW_LIBRARY_RENAME,
        label="Rename the packs of a library when it is added",
        section="New libraries",
        kind="switch",
        tip=True,
        help=(
            "The checked rules tidy the names of pack folders. Files and archives inside a pack are not renamed, "
            "opened or deleted. The old name of a pack can be restored from the pack's page."
        ),
        below="partials/naming_rules.html",
    ),
    _Row(
        slug="new-library-rules",
        setting=settings.NEW_LIBRARY_RULES,
        label="Naming rules",
        section="New libraries",
        kind="rules",
        within="new-library-rename",
    ),
    _Row(
        slug="new-library-cleanup",
        setting=settings.NEW_LIBRARY_CLEANUP,
        label="Clean-up steps",
        section="New libraries",
        kind="cleanup",
    ),
    _Row(
        slug="new-library-modelless",
        setting=settings.NEW_LIBRARY_MODELLESS,
        label="Packs with no model:",
        section="New libraries",
        kind="modelless",
        within="new-library-cleanup",
    ),
    _Row(
        slug="daily-backup-hour",
        setting=settings.DATABASE_BACKUP_HOUR,
        label="Daily backup at:",
        section="Daily backup",
        tip=True,
        help=(
            "The hour, from 0 to 23, on the server's clock. If the server is off at that hour, the backup is made when "
            "it starts again that day. No backup is made if nothing has changed since the last one. Default: 04:00."
        ),
        daily=database_copies.HERE,
        wide=True,
        page=DATABASE_PAGE,
    ),
    _Row(
        slug="daily-backup-pictures",
        setting=settings.DAILY_COPY_PICTURES,
        label="Include the pictures",
        section="Daily backup",
        kind="switch",
        tip=True,
        help=(
            "Adds the thumbnails, the covers and the pictures of the prints to the daily backup, which makes it much "
            "larger. If you restore a backup without them, they are made again. A backup with pictures waits up to an "
            "hour for other tasks to finish. After that, it is not made."
        ),
        effect=_daily_pictures_effect,
        page=DATABASE_PAGE,
    ),
    _Row(
        slug="database-copies",
        setting=settings.DATABASE_COPIES_KEPT,
        label="Daily backups kept:",
        section="Daily backup",
        tip=True,
        help=(
            "The number of daily backups to keep in the backup folder. Older ones are deleted, immediately if you "
            "lower the number. Backups made any other way are kept until you delete them. Default: 3. Maximum allowed "
            "value: 100"
        ),
        effect=_copies_effect,
        page=DATABASE_PAGE,
    ),
    _Row(
        slug="external-daily",
        setting=settings.EXTERNAL_DAILY,
        label="Also back up to the external folder",
        section="Daily backup",
        kind="switch",
        tip=True,
        help=(
            "Makes a second backup in the external folder, right after the daily backup. If the daily backup is off, "
            "neither is made."
        ),
        daily=database_copies.EXTERNAL,
        page=DATABASE_PAGE,
        shown=lambda config: config.external_backup_folder is not None,
    ),
    _Row(
        slug="external-daily-pictures",
        setting=settings.EXTERNAL_DAILY_PICTURES,
        label="Include the pictures in the external backup",
        section="Daily backup",
        kind="switch",
        tip=True,
        help=(
            "Adds the thumbnails, the covers and the pictures of the prints to the external backup, which makes it "
            "much larger. A backup with pictures waits up to an hour for other tasks to finish. After that, it is not "
            "made."
        ),
        effect=_external_pictures_effect,
        page=DATABASE_PAGE,
        shown=lambda config: config.external_backup_folder is not None,
    ),
    _Row(
        slug="external-copies",
        setting=settings.EXTERNAL_COPIES_KEPT,
        label="External daily backups kept:",
        section="Daily backup",
        tip=True,
        help=(
            "The number of daily backups to keep in the external folder. Older ones are deleted, immediately if you "
            "lower the number. Backups made any other way are kept until you delete them. Default: 7. Maximum allowed "
            "value: 100"
        ),
        effect=_external_copies_effect,
        page=DATABASE_PAGE,
        shown=lambda config: config.external_backup_folder is not None,
    ),
    _Row(
        slug="printer-technologies",
        setting=settings.PRINTER_TECHNOLOGIES,
        label="Printer technologies:",
        section="Printers",
        kind="ticks",
        choices=tuple(library_db.PRINTER_TYPE_NAMES.items()),
        tip=True,
        help=(
            "Select the technologies your printers may use. Unchecking a technology will not remove it from "
            "printers which already have it selected. Model files support only FDM and Resin."
        ),
        records=_technologies_kept,
    ),
    _Row(
        slug="print-folders",
        setting=settings.PRINT_FOLDERS,
        label="Print folders",
        section="Printers",
        kind="folders",
        tip=True,
        help=(
            "The Prints page lists the sliced files in these folders and their subfolders. If you add no "
            "folders, it lists the sliced files in your libraries."
        ),
    ),
    _Row(
        slug="spoolman",
        setting=settings.SPOOLMAN_URL,
        label="Spoolman's address:",
        section="Spoolman",
        kind="address",
        tip=True,
        help=(
            "The address you use to open Spoolman in a browser. The tool reads your filaments and spools from "
            "it. It changes nothing in Spoolman, except to add its own fields when you tell it to. Leave this "
            "empty if you do not use Spoolman."
        ),
        beside="partials/spoolman_holder.html",
        below="partials/spoolman_fields.html",
    ),
    _Row(
        slug="colour-same",
        setting=settings.COLOUR_SAME,
        label="Same",
        section="Color matches",
        line=_COLOR_TOLERANCE,
    ),
    _Row(
        slug="colour-close",
        setting=settings.COLOUR_CLOSE,
        label="Close",
        section="Color matches",
        line=_COLOR_TOLERANCE,
    ),
    _Row(
        slug="materials-alike",
        setting=settings.MATERIALS_ALIKE,
        label="Interchangeable materials:",
        section="Color matches",
        kind="lines",
        tip=True,
        help=(
            "Colors printed together are matched only within one material. Materials on the same line count as "
            "one. Write one group per line, separated by commas."
        ),
    ),
)
_BY_SLUG = {row.slug: row for row in _ROWS}


def _naming_rules(config: Config, conn: sqlite3.Connection) -> dict:
    return new_library_pages.naming_rules(
        settings.current(settings.NEW_LIBRARY_RULES, config, conn).value,
        on=settings.current(settings.NEW_LIBRARY_RENAME, config, conn).value,
    )


def _cleanup_steps(config: Config, conn: sqlite3.Connection) -> dict:
    return new_library_pages.cleanup_steps(
        settings.current(settings.NEW_LIBRARY_CLEANUP, config, conn).value,
        settings.current(settings.NEW_LIBRARY_MODELLESS, config, conn).value,
    )


def _row_context(row: _Row, config: Config, conn: sqlite3.Connection, *, error: str = "", typed: str = "") -> dict:
    current = settings.current(row.setting, config, conn)
    # Against the other settings as saved: what one comes to can depend on
    # another (the large-model size on the render limit).
    effect = (row.effect(settings.apply(config, conn), current.value), row.records(conn, current.value))
    can_be_off = row.setting.off is not None
    value = settings.value_when_on(row.setting, config, conn) if can_be_off else current.value
    return {
        "row": row,
        "current": current,
        # A tick box before the number, for a setting that can be off.
        # What was refused was typed with it ticked.
        "can_be_off": can_be_off,
        "is_off": can_be_off and not error and current.value == row.setting.off,
        "shown": typed if error else row.setting.text(value),
        "effect": " ".join(filter(None, effect)),
        "error": error,
        "daily_said": _daily_said(row, config, conn),
        **(_naming_rules(config, conn) if row.setting is settings.NEW_LIBRARY_RENAME else {}),
        **(_cleanup_steps(config, conn) if row.kind == "cleanup" else {}),
    }


def _daily_said(row: _Row, config: Config, conn: sqlite3.Connection) -> daily_backup.DailyStatus | None:
    if not row.daily:
        return None
    if row.daily == database_copies.EXTERNAL:
        return daily_backup.external_status(conn, config)
    return daily_backup.status(conn)


def print_folders_row(
    config: Config,
    conn: sqlite3.Connection,
    *,
    error: str = "",
    typed: str = "",
    waiting: int = 0,
    moving: int = 0,
) -> dict:
    """The print folders' row (partials/print_folders.html): each folder
    and whether it is there, the Add box with what was typed after a
    refusal, and `waiting`, how many prints an Add would take off the
    Prints page, which it has not done until that is pressed. `moving` is
    the folder whose new path was refused (print_folders.number_of): the
    refusal is under its box then, and not under Add's."""
    row = _BY_SLUG["print-folders"]
    current = settings.current(row.setting, config, conn)
    return {
        "row": row,
        "current": current,
        "folders": [
            {
                "path": str(folder),
                "there": print_folders.is_there(conn, folder),
                "number": print_folders.number_of(folder),
            }
            for folder in current.value
        ],
        "moving": moving,
        "error": error,
        "typed": typed,
        "waiting": waiting,
    }


def page_rows(page: str) -> list[_Row]:
    """The rows on one page, in order."""
    return [row for row in _ROWS if row.page == page]


def _sections(
    config: Config,
    conn: sqlite3.Connection,
    *,
    failed: str,
    error: str,
    typed: str,
    moving: int = 0,
    page: str = "/admin/settings",
) -> list:
    """The page's rows by their section, a refused one with what was typed.
    Rows on one line are one entry, with `line` and its `boxes`."""
    sections: dict[str, list[dict]] = {}
    for row in page_rows(page):
        if row.within or not row.shown(config):
            continue
        refused = row.slug == failed
        said = {"error": error if refused else "", "typed": typed if refused else ""}
        if row.kind == "folders":
            context = print_folders_row(config, conn, **said, moving=moving if refused else 0)
        else:
            context = _row_context(row, config, conn, **said)
        shown = sections.setdefault(row.section, [])
        if row.line is None:
            shown.append(context)
        elif shown and shown[-1].get("line") is row.line:
            shown[-1]["boxes"].append(context)
        else:
            shown.append({"line": row.line, "boxes": [context]})
    return list(sections.items())


@router.get("/admin/settings")
def settings_page(
    request: Request,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
):
    # What the press that brought the person here said
    # (webui/notices.py), once: no longer in the address.
    said = notices.taken(request)
    setting = said.get("setting", "")
    error = said.get("error", "")
    typed = said.get("typed", "")
    moving = int(said.get("moving", 0))
    sections = _sections(config, conn, failed=setting, error=error, typed=typed, moving=moving)
    return render(
        request,
        "admin/settings.html",
        {
            "sections": sections,
            "section_help": _SECTION_HELP,
            **_default_library(config, conn, said.get("library_error", "")),
            "user": session,
        },
    )


def after_saving(
    request: Request, setting: settings.Setting, session, config: Config, conn: sqlite3.Connection
) -> None:
    """What a setting just saved sets off, whichever page saved it."""
    if setting is settings.DATABASE_COPIES_KEPT:
        # Lowered, the copies beyond it go now, not at the next start.
        appdata.prune_database_copies(
            config.backup_path,
            settings.saved_or_default(conn, settings.DATABASE_COPIES_KEPT),
            ours_only=not config.backup_folder_is_ours,
            who=session["display_name"],
            database_id=appdata.live_database_id(config.database_path),
        )
    if setting is settings.SPOOLMAN_URL:
        # The heartbeat checks the new address from its next check
        # (webui/spoolman_watch.py), which never reads the database.
        request.app.state.spoolman_watch.follow(spoolman_watch.address_in_force(config, conn))
    if setting is settings.EXTERNAL_COPIES_KEPT:
        external = database_copies.external_state(config)
        if external is not None and external.ok:
            appdata.prune_database_copies(
                external.path,
                settings.saved_or_default(conn, settings.EXTERNAL_COPIES_KEPT),
                ours_only=True,
                who=session["display_name"],
                database_id=appdata.live_database_id(config.database_path),
            )


@router.post("/admin/settings/{slug}")
def change_setting(
    request: Request,
    slug: str,
    value: list[str] = Form([]),
    ticked: list[str] = Form([]),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Save one setting. A value the page will not take is refused under
    the box, and nothing is saved.

    Ticks post a value each, joined by commas; a switch posts "off" from
    its hidden input and "on" after it when ticked, and the last wins. So
    does the tick box of a setting that can be turned off, as `ticked`:
    unticked, whatever is in the box is left alone; ticked again, the box
    was greyed and posts nothing, so the number it showed is taken."""
    row = _BY_SLUG.get(slug)
    # The print folders change by their own Add and Remove, which say
    # first what leaves the Prints page (webui/routes_folders.py).
    if row is None or row.kind == "folders":
        raise HTTPException(status_code=404)
    typed = ",".join(value) if row.kind in ("ticks", "rules", "cleanup") else (value[-1] if value else "")
    if row.kind == "cleanup" and {"all", "none"} & set(value):
        # Select all and Clear all, which send the boxes too.
        typed = ",".join(settings.CLEANUP_STEPS if "all" in value else ())
    if row.setting.off is not None and ticked:
        if ticked[-1] != "on":
            typed = row.setting.text(row.setting.off)
        elif not value:
            typed = row.setting.text(settings.value_when_on(row.setting, config, conn))
    error = ""
    try:
        settings.save(conn, row.setting, typed, user_id=session["user_id"], box_on=ticked[-1:] == ["on"])
    except settings.SettingRefused as exc:
        error = str(exc)
    if not error:
        after_saving(request, row.setting, session, config, conn)
    if request.headers.get("hx-request") and row.kind == "rules":
        return render(request, "partials/naming_rules.html", _naming_rules(config, conn))
    if request.headers.get("hx-request") and row.kind in ("cleanup", "modelless"):
        return render(request, "partials/new_library_cleanup.html", _cleanup_steps(config, conn))
    if request.headers.get("hx-request"):
        drawn = "partials/setting_box.html" if row.line else "partials/setting.html"
        response = render(request, drawn, _row_context(row, config, conn, error=error, typed=typed))
        if row.setting in (settings.DATABASE_COPIES_KEPT, settings.EXTERNAL_COPIES_KEPT) and not error:
            response.headers["HX-Trigger"] = "copies-changed"
        return response
    if error:
        return notices.redirect(request, row.page, setting=slug, error=error, typed=typed)
    return RedirectResponse(row.page, status_code=303)


# --- Spoolman ---
#
# Beside the address, whether it answers: a tick or a cross with what it
# says behind it, and which of the tool's fields it has behind the (i).
# Under it, the setup's button while a field is missing. Asked of
# Spoolman after the page is drawn, by the row's own partial, so an
# address that does not answer costs its 3 s there and not the page.
# Neither route takes an address: each reads the one in force.

def _fields_said(fields: tuple[spoolman.SetupField, ...]) -> str:
    """"Color family and Dry first on filaments; Format on spools"."""
    parts = []
    for entity in spoolman.ENTITIES:
        names = [field.name for field in fields if field.entity == entity]
        if names:
            listed = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
            parts.append(f"{listed} on {entity}s")
    return "; ".join(parts)


def _problem(exc: spoolman.SpoolmanError) -> str:
    """What the page says when the address does not give an answer the
    tool can read."""
    if isinstance(exc, spoolman.SpoolmanUnreachable):
        return "Spoolman does not answer at this address."
    if exc.redirect:
        return "This address leads to another one. Open Spoolman in your browser, and type the address shown there."
    if exc.status in (401, 403):
        return "Spoolman asks for a login at this address. The tool cannot log in to Spoolman."
    if exc.status is None or exc.status == 404:
        return "Something answers at this address, but it does not look like Spoolman."
    return f"Spoolman answered with an error (HTTP {exc.status})."


def _spoolman_state(
    request: Request, address: str, *, result: spoolman.SetupResult | None = None, problem: str = ""
):
    look = None
    if address and not problem:
        try:
            look = spoolman.look(address)
        except spoolman.SpoolmanError as exc:
            problem = _problem(exc)
    fields = look.fields if look is not None else None
    return render(
        request,
        "partials/spoolman_state.html",
        {
            "address": address,
            "help": _BY_SLUG["spoolman"].help,
            "look": look,
            "problem": problem,
            "present": _fields_said(fields.present) if fields else "",
            "missing": _fields_said(fields.missing) if fields else "",
            "added": _fields_said(result.added) if result else "",
            "refused": _fields_said(tuple(field for field, _ in result.refused)) if result else "",
        },
    )


@router.get("/admin/settings/spoolman/state")
def spoolman_state(
    request: Request,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
):
    return _spoolman_state(request, settings.current(settings.SPOOLMAN_URL, config, conn).value)


@router.post("/admin/settings/spoolman/setup")
def spoolman_setup(
    request: Request,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Add the tool's fields Spoolman lacks, and only those."""
    address = settings.current(settings.SPOOLMAN_URL, config, conn).value
    result, problem = None, ""
    if not address:
        problem = "No Spoolman address is set."
    else:
        try:
            result = spoolman.run_setup(address)
        except spoolman.SpoolmanError as exc:
            problem = _problem(exc)
    if not request.headers.get("hx-request"):
        return RedirectResponse("/admin/settings#setting-spoolman", status_code=303)
    return _spoolman_state(request, address, result=result, problem=problem)


# --- the default library ---
#
# The one setting of the libraries that concerns the tool as a whole. What
# is one library's own is on its tab of the Libraries page
# (webui/routes_library_settings.py).


def _default_library(config: Config, conn: sqlite3.Connection, error: str = "") -> dict:
    """The default library's line. Each share is asked once, now, whether a
    new pack can go into it, and the default as its own share has just
    answered: read before, a share that came back since it was last looked
    at was offered twice."""
    library_folders.sync(conn, config)
    default = library_folders.default_folder(conn, config)
    choices, default_refusal = [], None
    for library in library_folders.folders(conn):
        refused = library_folders.refusal(conn, library, consequence=library_folders.NO_NEW_PACKS)
        if refused.sentence is None:
            choices.append(library)
        elif default is not None and library.id == default.id:
            default_refusal = refused.sentence
    return {"default": default, "choices": choices, "default_refusal": default_refusal, "default_error": error}


@router.post("/admin/settings/libraries/default")
def choose_default_library(
    request: Request,
    folder_id: int = Form(0),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
):
    """The default library, from the writable ones that are there.
    Answers with its own line."""
    error = ""
    try:
        library_folders.choose_default(conn, config, folder_id, user_id=session["user_id"])
    except library_folders.LibraryRefused as exc:
        error = str(exc)
    if request.headers.get("hx-request"):
        return render(request, "partials/library_default.html", _default_library(config, conn, error))
    if error:
        return notices.redirect(request, "/admin/settings#settings-libraries", library_error=error)
    return RedirectResponse("/admin/settings#settings-libraries", status_code=303)
