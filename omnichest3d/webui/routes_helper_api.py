"""The JSON API an optional client helper talks to (architecture.md,
"Client computers and API keys" and "The helper relay"). Steps 1 and 2 of
the helper's build order: pairing, the call that proves a key works, and
the relay - the long poll a helper waits on for work and the call it
reports each result with.

Different from every other router on purpose:

- JSON only, under a versioned prefix, because the client is a separately
  distributed program that must keep working across server versions.
- No templates, no cookies read or set, and so no CSRF: a helper has no
  cookies to ride on. Request bodies must be `application/json` (FastAPI's
  default strictness), which a browser cannot send cross-site without a
  preflight this API never answers.
- Never redirected. A bad or missing key is a JSON 401 from
  deps.require_computer, not the login page.
- Secrets travel in POST bodies only, never in a URL: server.log records
  every request line and admins can read it on the Logs page. Responses
  carrying a secret are marked `Cache-Control: no-store`, and no secret
  is ever logged.

The two pairing endpoints need no login. They grant nothing by
themselves - a key only comes into existence once a logged-in user has
typed the code into /computers and confirmed - which is what keeps them
compatible with "Authentication is mandatory".
"""

from __future__ import annotations

import logging
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field, field_validator, model_validator
from starlette.concurrency import run_in_threadpool

from omnichest3d import deletions, library_db, library_folders, version
from omnichest3d.config import Config
from omnichest3d.paths import ensure_within
from omnichest3d.webui import activity, client_folders, helper_dist, pairing, printer_glance, printer_view
from omnichest3d.webui import relay as relay_mod
from omnichest3d.webui import tool_warnings
from omnichest3d.webui.deps import (
    authenticate_computer,
    get_config,
    get_db,
    get_printer_glance,
    get_relay,
    require_computer,
    sees_hidden,
)
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.printer_glance import PrinterGlance
from omnichest3d.webui.relay import HelperState, Identity, Relay, Slicer

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/helper/v1", route_class=FormRoute)

_NO_STORE = {"Cache-Control": "no-store"}

# How long the long poll waits for the write lock to record a visit
# (_authenticate_briefly).
_VISIT_BUSY_TIMEOUT_MS = 500
# How many fresh user codes to try when one collides with a live code.
# With 20 ** 8 codes and at most MAX_PENDING_PAIRINGS live ones, a second
# attempt is already vanishingly rare.
_USER_CODE_ATTEMPTS = 5


# How many pack folders a helper is given to find the library with. A
# handful is enough to tell the library from a folder that happens to
# have one pack's name in it, and few enough that checking them over a
# network share is quick.
LIBRARY_SAMPLES = 8

# The most libraries a helper may say it has a folder for. Far more than
# anyone keeps; a cap so one body cannot carry thousands of roots.
MAX_LIBRARIES = 64


# Each body is one JSON object with one field. `embed=True` is what makes
# FastAPI expect {"computer_name": ...} rather than a bare string.
ComputerName = Annotated[str, Body(embed=True, min_length=1, max_length=pairing.MAX_SECRET_LENGTH)]
DeviceCode = Annotated[str, Body(embed=True, min_length=1, max_length=pairing.MAX_SECRET_LENGTH)]


# What a helper reports about itself (relay.HelperState). Pydantic's
# default of ignoring unknown fields is kept on purpose: a newer helper
# talking to this server must keep working.
MAX_SLICERS = 32
MAX_DETAIL_LENGTH = 512
_SLICER_TEXT_MAX = 64
_VERSION_MAX = 32
_BUILT_AT_MAX = 40
_FORMAT = re.compile(r"[a-z0-9]{1,10}")
# A format that a server before 0.2.3 refuses the whole report for comes in a
# field of its own, `more_formats`, which such a server passes over: two words,
# "gcode.3mf" (content_kinds.opened_as), and any after the 32nd.
_MORE_FORMAT = re.compile(r"[a-z0-9]{1,10}(\.[a-z0-9]{1,10})?")
# The failure codes a result may carry; anything else a newer helper
# sends is kept as "other".
RESULT_ERRORS = frozenset(
    {
        "not_mapped",
        "not_found",
        # The library's share is not open on the computer, and its helper
        # offers to open it.
        "share_closed",
        "unknown_slicer",
        "unsupported_format",
        "launch_failed",
        "unsupported",
        "other",
    }
)


def _none_is_empty(value):
    """A list the helper sends as null is an empty one. Go writes a slice
    it never filled as `null`, and the helper's first wait goes out before
    its slicers are scanned. Refused with a 422, its tray would say it
    cannot reach the server, and a computer with no slicer switched on, or
    no library folder chosen yet, would be refused at every wait."""
    return [] if value is None else value


class HelperInfo(BaseModel):
    version: str = Field("", max_length=256)
    platform: str = Field("", max_length=256)
    # When the helper was built (RFC 3339), which orders two builds of one
    # version (helper_dist.is_older). An old helper sends none.
    built_at: str = Field("", max_length=64)
    kinds: list[Annotated[str, Field(max_length=32)]] = Field(default_factory=list, max_length=16)

    _kinds_none_is_empty = field_validator("kinds", mode="before")(_none_is_empty)


class SlicerReport(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")
    name: str = Field(min_length=1, max_length=256)
    version: str = Field("", max_length=256)
    technologies: list[Literal["fdm", "resin"]] = Field(min_length=1, max_length=2)
    formats: list[str] = Field(min_length=1, max_length=32)
    more_formats: list[str] = Field(default_factory=list, max_length=96)

    _more_none_is_empty = field_validator("more_formats", mode="before")(_none_is_empty)

    @field_validator("formats", mode="before")
    @classmethod
    def _one_spelling(cls, value):
        # ".STL" and "stl" are the same format.
        if not isinstance(value, list):
            return value
        return [v.strip().lower().lstrip(".") if isinstance(v, str) else v for v in value]

    @field_validator("formats")
    @classmethod
    def _plain_extensions(cls, value: list[str]) -> list[str]:
        for fmt in value:
            if not _FORMAT.fullmatch(fmt):
                raise ValueError(f"not a file extension: {fmt[:16]!r}")
        return value

    @field_validator("more_formats")
    @classmethod
    def _those_known(cls, value: list[str]) -> list[str]:
        # A later helper's words are passed over, not refused.
        return [fmt for fmt in value if _MORE_FORMAT.fullmatch(fmt)]


class LibraryReport(BaseModel):
    # A server library root (one of whoami's server.libraries) this helper
    # has a local folder for, or null. Capped per root.
    root: str | None = Field(None, max_length=4096)


class DownloadsReport(BaseModel):
    # The server's download folder (whoami's server.downloads) this helper
    # has a local folder for, or null.
    root: str | None = Field(None, max_length=4096)


class PrintsReport(BaseModel):
    # One of the server's print folders (whoami's server.prints) this
    # helper has a local folder for, or null.
    root: str | None = Field(None, max_length=4096)


class WaitBody(BaseModel):
    helper: HelperInfo
    slicers: list[SlicerReport] = Field(default_factory=list, max_length=MAX_SLICERS)
    # Every library this helper has a folder for. A helper up to 0.1.5
    # also sends one of them as `library: {root}`, which is not read.
    libraries: list[LibraryReport] = Field(default_factory=list, max_length=MAX_LIBRARIES)
    # The download folder, when this helper has a folder for it. None from
    # a helper without one, and from one from before it.
    downloads: DownloadsReport | None = None
    # The print folders it has a folder for. None from a helper from before
    # them.
    prints: list[PrintsReport] = Field(default_factory=list, max_length=MAX_LIBRARIES)
    # What was running when this helper last asked, as the stamp its last
    # wait answered (activity.running_stamp). None from a helper from
    # before it.
    activity: str | None = Field(None, max_length=64)

    _lists_none_are_empty = field_validator("slicers", "libraries", "prints", mode="before")(_none_is_empty)

    @model_validator(mode="after")
    def _unique_slicers(self):
        ids = [s.id for s in self.slicers]
        if len(ids) != len(set(ids)):
            raise ValueError("slicer ids must be unique")
        return self


class ResultBody(BaseModel):
    ok: bool
    error: str | None = Field(None, max_length=64)
    detail: str = Field("", max_length=4096)


def _client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def _identity(computer: sqlite3.Row) -> dict:
    """The computer and the account its key belongs to. The helper shows
    the account ("Paired with ...") so a code typed in by the wrong
    person is noticed on the computer itself."""
    return {
        "computer": {"id": computer["computer_id"], "name": computer["computer_name"]},
        "user": {"id": computer["user_id"], "display_name": computer["display_name"], "role": computer["role"]},
    }


def _server_libraries(config: Config, host: str | None = None) -> list[dict]:
    """Every library not set aside, as {root, label, share}, oldest
    first - `share` the address of the share it is on, as computers open
    it: the one an admin typed, else the one the server works out from
    its own mount, as for the download folder, or None where neither
    says. `host` is as in _server_downloads. On a connection of its own,
    which the long poll must not hold open."""
    conn = library_db.connect(config.database_path)
    try:
        return [
            {
                "root": str(library.path),
                "label": library.label,
                "share": library.share_address or client_folders.share(conn, library.path, host=host),
            }
            for library in library_folders.folders(conn)
            if library.set_aside_at is None
        ]
    finally:
        conn.close()


def _server_downloads(config: Config, role: str, host: str | None = None) -> dict | None:
    """The download folder, as {root, share}, for an admin's computer,
    and None for any other account's: what waits in it is the Import
    page's, which only an admin sees. `share` is the address the server
    works out from its own mount, or None; `host` is the name the helper
    reached the tool by, which names the server of a container's mapped
    folder. On a connection of its own, as _server_libraries reads."""
    if role != "admin":
        return None
    conn = library_db.connect(config.database_path)
    try:
        return {"root": str(config.stl_dl_path), "share": client_folders.share(conn, config.stl_dl_path, host=host)}
    finally:
        conn.close()


def _server_prints(config: Config, host: str | None = None) -> list[dict]:
    """The print folders that are in no library, as {root, label, share},
    for every account's computer: each account sees the Prints page. Two
    of one name go by their whole path. On a connection of its own, as
    _server_libraries reads."""
    conn = library_db.connect(config.database_path)
    try:
        roots = client_folders.print_roots(conn, config)
        names = [root.name for root in roots]
        return [
            {
                "root": str(root),
                "label": root.name if names.count(root.name) == 1 else str(root),
                "share": client_folders.share(conn, root, host=host),
            }
            for root in roots
        ]
    finally:
        conn.close()


def _tested_slicers(config: Config, platform: str) -> list[str]:
    """The slicers ticked as tested on the Computers page for `platform`'s
    helpers, for the helper's tray (per platform) - on a connection of
    its own, as _server_libraries reads."""
    conn = library_db.connect(config.database_path)
    try:
        return sorted(library_db.tested_slicers(conn, platform))
    finally:
        conn.close()


def _gone() -> JSONResponse:
    # One answer for unknown, expired, already collected, a lost race,
    # and an overwrite target revoked in the meantime: every one of them
    # means the same thing to the helper - start again.
    return JSONResponse(
        {"detail": "This pairing has expired or does not exist. Start again."},
        status_code=404,
        headers=_NO_STORE,
    )


@router.get("/hello")
def hello():
    """Enough for the helper to tell that an address a user typed in is
    an OmniChest 3D server, and one it can talk to. It needs no key and
    says nothing else: the name of the service and the version of this
    API (architecture.md, "Authentication is mandatory")."""
    return {"service": "OmniChest 3D", "api": 1}


@router.post("/pairings", status_code=201)
def start_pairing(computer_name: ComputerName, request: Request, conn: sqlite3.Connection = Depends(get_db)):
    name = pairing.clean_computer_name(computer_name) or pairing.FALLBACK_COMPUTER_NAME
    device_code = pairing.new_device_code()
    for _ in range(_USER_CODE_ATTEMPTS):
        user_code = pairing.new_user_code()
        try:
            pairing_id = library_db.add_computer_pairing(
                conn,
                device_code_hash=pairing.hash_secret(device_code),
                user_code=user_code,
                computer_name=name,
                requested_ip=_client_ip(request),
                expires_at=pairing.pairing_expiry_iso(),
                max_pending=pairing.MAX_PENDING_PAIRINGS,
            )
        except sqlite3.IntegrityError:
            continue
        break
    else:
        raise RuntimeError("could not draw a free pairing code")
    if pairing_id is None:
        logger.warning(
            "refused a computer pairing from %s: %d already waiting",
            _client_ip(request),
            pairing.MAX_PENDING_PAIRINGS,
        )
        return JSONResponse(
            {"detail": "Too many pairings are waiting. Try again in a minute."},
            status_code=429,
            headers={"Retry-After": "60"},
        )
    logger.info("computer pairing requested for %r from %s", name, _client_ip(request))
    return JSONResponse(
        {
            "device_code": device_code,
            "user_code": pairing.format_user_code(user_code),
            "verification_path": "/computers",
            "expires_in": int(pairing.PAIRING_LIFETIME.total_seconds()),
            "interval": pairing.POLL_INTERVAL_SECONDS,
        },
        status_code=201,
        headers=_NO_STORE,
    )


@router.post("/pairings/poll")
def poll_pairing(
    device_code: DeviceCode,
    conn: sqlite3.Connection = Depends(get_db),
    relay: Relay = Depends(get_relay),
):
    device_code_hash = pairing.hash_secret(device_code)
    found = library_db.get_computer_pairing_by_device_code(conn, device_code_hash)
    if found is None:
        return _gone()
    if found["approved_user_id"] is None:
        remaining = _seconds_until(found["expires_at"])
        return JSONResponse(
            {"status": "pending", "interval": pairing.POLL_INTERVAL_SECONDS, "expires_in": remaining},
            headers=_NO_STORE,
        )
    api_key = pairing.new_api_key()
    computer = library_db.claim_computer_pairing(conn, device_code_hash, pairing.hash_secret(api_key))
    if computer is None:
        return _gone()
    if found["replace_computer_id"] is not None:
        # The old key just stopped working: end its waits now, not at
        # their timeout.
        relay.forget(computer["computer_id"])
    logger.info(
        "computer %r (id %d) paired for %s",
        computer["computer_name"],
        computer["computer_id"],
        computer["display_name"],
    )
    return JSONResponse({"status": "paired", "api_key": api_key, **_identity(computer)}, headers=_NO_STORE)


@router.get("/whoami")
def whoami(
    request: Request,
    computer: sqlite3.Row = Depends(require_computer),
    config: Config = Depends(get_config),
):
    """Who the key belongs to, which server libraries the helper should ask
    the user to find a local folder for, and which helper version this
    server ships for the platform the helper names in its User-Agent - so an
    old one can say so in its menu, and a Linux one is compared with the
    Linux build. A helper that names no platform is a Windows one.

    `server.libraries` is every library not set aside, each a root and the
    label the WebUI shows. The default library's root, which a helper from
    before the list knew alone as `server.library_root`, is no longer sent."""
    shipped = helper_dist.shipped(helper_dist.helper_platform(request.headers.get("user-agent")))
    return {
        **_identity(computer),
        "server": {
            "version": version.shown(),
            "libraries": _server_libraries(config, request.url.hostname),
            # Null for an account that is no admin's.
            "downloads": _server_downloads(config, computer["role"], request.url.hostname),
            "prints": _server_prints(config, request.url.hostname),
        },
        "helper": _offered(shipped),
    }


def _offered(shipped: helper_dist.Shipped | None) -> dict | None:
    """The helper this server offers, as whoami and every wait answer say
    it: its version, and its build time, which orders two builds of one
    version as the helper's installer does. And its size and SHA-256,
    which a helper that fetches its own update, the Mac's, holds the
    download to before it unpacks it. A helper from before ignores them."""
    if shipped is None:
        return None
    return {
        "version": shipped.version,
        "built_at": shipped.built_at,
        "size": shipped.size_bytes,
        "sha256": shipped.sha256,
    }


@router.get("/download")
def download_update(request: Request, computer: sqlite3.Row = Depends(require_computer)):
    """The helper this server offers for the platform the asking helper
    names in its User-Agent, behind the helper's key: the Mac helper
    fetching its own update from its menu, which a download in Safari
    would mark, bringing macOS's six steps back at every update. The
    same file the Computers page serves, with no browser in between; the
    helper checks it against the size and SHA-256 its wait answer gave
    before it unpacks it."""
    platform = helper_dist.helper_platform(request.headers.get("user-agent"))
    shipped = helper_dist.shipped(platform)
    if shipped is None:
        raise HTTPException(
            status_code=404, detail=f"This server has no helper built for {helper_dist.PLATFORM_LABELS[platform]}."
        )
    logger.info(
        "computer %r (id %d) of %s fetched helper %s (%s)",
        computer["computer_name"],
        computer["computer_id"],
        computer["display_name"],
        shipped.version,
        platform,
    )
    return FileResponse(
        shipped.path,
        media_type=shipped.media_type,
        filename=shipped.file_name,
        headers={"X-Content-Type-Options": "nosniff", **_NO_STORE},
    )


@router.get("/library/samples")
def library_samples(
    computer: sqlite3.Row = Depends(require_computer),
    conn: sqlite3.Connection = Depends(get_db),
    root: str = Query(..., max_length=4096),
):
    """A few pack folders this computer's account may see, as path
    segments under the root of the library at `root`. Every helper names
    one: the default library a helper from before the list was answered
    about without it is no longer assumed.

    The server cannot check a path on the client, so the helper checks
    for itself: it looks for these folders under each place the library
    could be, and only keeps one where they are really there. They name
    packs the account can already see on the pack list, and nothing else.
    """
    library = library_folders.folder_at(conn, root)
    if library is None or library.set_aside_at is not None:
        return JSONResponse({"detail": "The server has no library at that path."}, status_code=404)
    resolved_root = library.path.resolve()
    samples: list[list[str]] = []
    for folder in library_db.sample_pack_folders(
        conn, include_hidden=sees_hidden(computer), limit=LIBRARY_SAMPLES, folder_id=library.id
    ):
        try:
            inside = ensure_within(Path(folder), library.path, action="read", root_label="the library")
            samples.append(list(inside.relative_to(resolved_root).parts))
        except (RuntimeError, OSError, ValueError):
            # A pack whose folder resolves out of its library - through a
            # link. It says nothing about where this library is.
            continue
    return {"library_root": str(library.path), "label": library.label, "samples": samples}


@router.get("/downloads/samples")
def downloads_samples(
    computer: sqlite3.Row = Depends(require_computer),
    config: Config = Depends(get_config),
):
    """A few of the files waiting in the download folder, as path segments
    under it, for an admin's helper to find the folder by, as it finds a
    library by its pack folders."""
    if computer["role"] != "admin":
        return JSONResponse({"detail": "Only an admin's computer is told of the download folder."}, status_code=403)
    return {"root": str(config.stl_dl_path), "samples": client_folders.download_samples(config.stl_dl_path)}


@router.get("/prints/samples")
def prints_samples(
    computer: sqlite3.Row = Depends(require_computer),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    root: str = Query(..., max_length=4096),
):
    """A few of the print files in the print folder at `root`, as path
    segments under it, for a helper to find the folder by. They are files
    the Prints page lists to every account."""
    found = next((folder for folder in client_folders.print_roots(conn, config) if str(folder) == root), None)
    if found is None:
        return JSONResponse({"detail": "The server has no print folder at that path."}, status_code=404)
    return {"root": root, "samples": client_folders.print_samples(conn, found)}


@router.get("/printers")
def printers(
    computer: sqlite3.Row = Depends(require_computer),
    conn: sqlite3.Connection = Depends(get_db),
    glance: PrinterGlance = Depends(get_printer_glance),
    states: bool = False,
):
    """What each monitored printer is doing, one line each, for the tray
    menu, and `poll`: the seconds until the helper should ask again.

    With `states`, which a helper from 0.1.7's Printers menu on asks with,
    it is every printer in use, each with its `state`, and `states` names
    the six in the menu's order (printer_view.for_menu). Without, the
    answer is what an older helper knows.

    The printers are the Printers page's live panels - active, with an
    address, and live status on - in the page's order, and open to any
    account, as that page is. The line is written here rather than in the
    helper so that it can change without a helper update, which is always
    manual. `online` is false only for a printer nothing answered at.
    `web_url` is the printer's own front page, root only
    (printer_glance.web_address), which a click on the line opens."""
    every_printer = library_db.list_printers(conn)
    watched = glance.watched(every_printer)
    poll = printer_glance.HELPER_POLL_SECONDS if watched else printer_glance.IDLE_POLL_SECONDS
    if not states:
        return {"printers": [entry for _, _, entry in watched], "poll": poll}
    return {
        "printers": printer_view.for_menu(every_printer, watched),
        "states": [{"key": key, "name": name} for key, name in printer_view.STATE_NAMES.items()],
        "poll": poll,
    }


@router.get("/activity")
def helper_activity(
    request: Request,
    computer: sqlite3.Row = Depends(require_computer),
):
    """What the server is doing, for the helper to show in its tray one day:
    the tasks running, the paused ones and the last results, and `poll`, the
    seconds until it should ask again - the shape /printers has. Drawn from
    the snapshot the top bar is (webui/activity.py); a viewer's key gets what
    a viewer's bar shows, the plain words and each task's share, nothing
    paused or finished.

    The helper's two-way rule holds here: a field added later is one an
    older helper ignores, and a `kind` it does not know it shows by its
    `words`.

    `warnings` are the tool's, as the top bar's orange icon lists them
    (webui/tool_warnings.py), for every key, a plain user's too: a page an
    account cannot open is sent as none. A helper from before ignores them."""
    state = request.app.state
    answer = activity.as_json(activity.snapshot(state), admin=computer["role"] == "admin")
    answer["warnings"] = tool_warnings.as_json(tool_warnings.of(state).listed(), computer["role"])
    return answer


@router.delete("/computer", status_code=204)
def revoke_self(
    computer: sqlite3.Row = Depends(require_computer),
    conn: sqlite3.Connection = Depends(get_db),
    relay: Relay = Depends(get_relay),
):
    """The helper removing its own computer, which is how uninstalling
    leaves nothing behind on the server. A key can only ever delete the
    computer it belongs to."""
    library_db.delete_client_computer(conn, computer["computer_id"])
    relay.forget(computer["computer_id"])
    deletions.log.info(
        "the computer “%s” of %s (computer %d) revoked itself",
        computer["computer_name"],
        computer["display_name"],
        computer["computer_id"],
    )
    return Response(status_code=204)


def _authenticate_briefly(request: Request) -> sqlite3.Row:
    """deps.authenticate_computer on a connection of its own, closed
    before returning: a get_db connection would stay open for the whole
    long poll, since FastAPI tears dependencies down only after the
    response.

    The visit is the only thing this connection writes, and it is skipped
    when the write lock is held, so it waits half a second for the lock
    rather than the 30 s every connection gets. A poll behind a held lock
    used to wait those 30 s and then fail."""
    conn = library_db.connect(request.app.state.config.database_path)
    try:
        conn.execute(f"PRAGMA busy_timeout = {_VISIT_BUSY_TIMEOUT_MS}")
        return authenticate_computer(conn, request)
    finally:
        conn.close()


async def _waiting_computer(request: Request) -> sqlite3.Row:
    return await run_in_threadpool(_authenticate_briefly, request)


def _record_helper(request: Request, computer: sqlite3.Row, state: HelperState) -> None:
    """Keeps the helper a computer's wait says it runs on its row, so a
    computer whose helper is not running still says what it ran, and an
    older one is told. Written only when it changed, which is once a
    helper start at most, and each change is logged. On a connection of
    its own, as the visit is, and skipped when the write lock is held: the
    next wait finds the row still different and writes it then."""
    told = (state.version, state.platform_name, state.built_at)
    before = (computer["helper_version"], computer["helper_platform"], computer["helper_built_at"])
    if told == before:
        return
    conn = library_db.connect(request.app.state.config.database_path)
    try:
        conn.execute(f"PRAGMA busy_timeout = {_VISIT_BUSY_TIMEOUT_MS}")
        written = library_db.set_client_computer_helper(
            conn, computer["computer_id"], version=told[0], platform=told[1], built_at=told[2]
        )
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 0xFF not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise
        logger.info(
            "did not record the helper of computer %r (id %d): the database was busy; its next wait will",
            computer["computer_name"],
            computer["computer_id"],
        )
        return
    finally:
        conn.close()
    if written:
        logger.info(
            "computer %r (id %d) of %s runs helper %s (%s)%s",
            computer["computer_name"],
            computer["computer_id"],
            computer["display_name"],
            told[0] or "of no version",
            told[1],
            f", was {before[0]}" if before[0] else ", the first recorded",
        )


def _state_from(body: WaitBody) -> HelperState:
    roots = (library.root for library in body.libraries)
    return HelperState(
        version=pairing.clean_text(body.helper.version, _VERSION_MAX),
        platform=pairing.clean_text(body.helper.platform, _VERSION_MAX),
        built_at=pairing.clean_text(body.helper.built_at, _BUILT_AT_MAX),
        kinds=frozenset(body.helper.kinds) & relay_mod.KINDS,
        slicers=tuple(
            Slicer(
                id=s.id,
                name=pairing.clean_text(s.name, _SLICER_TEXT_MAX) or s.id,
                version=pairing.clean_text(s.version, _VERSION_MAX),
                technologies=tuple(dict.fromkeys(s.technologies)),
                formats=frozenset(s.formats) | frozenset(s.more_formats),
            )
            for s in body.slicers
        ),
        library_roots=tuple(dict.fromkeys(root for root in roots if root)),
        downloads_root=(body.downloads.root if body.downloads is not None else None) or "",
        print_roots=tuple(dict.fromkeys(folder.root for folder in body.prints if folder.root)),
    )


@router.post("/wait")
async def wait(
    body: WaitBody,
    request: Request,
    computer: sqlite3.Row = Depends(_waiting_computer),
    relay: Relay = Depends(get_relay),
):
    """The long poll (architecture.md, "The helper relay"). Answers as
    soon as something is queued for this computer, or with nothing after
    relay.WAIT_SECONDS. The body is the helper's current state, sent every
    time, so a restarted server knows it again within one wait.

    It also answers, with nothing, within a second of a task starting,
    ending, pausing or resuming: the answer's `activity` stamp then
    differs from the one the helper sent, and its tray asks what is
    running at once, instead of within the 30 seconds its own ask takes
    while nothing runs. A helper from before sends no stamp, and is
    compared with what was running when its wait began, so a task that
    goes on never answers it early."""
    identity = Identity(computer["computer_id"], computer["user_id"], computer["computer_name"])
    seen = body.activity if body.activity is not None else activity.running_stamp(request.app.state)

    async def should_stop() -> str | None:
        if request.app.state.stopping():
            return relay_mod.ENDED_STOPPING
        if await request.is_disconnected():
            return relay_mod.ENDED_DISCONNECTED
        if activity.running_stamp(request.app.state) != seen:
            return relay_mod.ENDED_ACTIVITY
        return None

    state = _state_from(body)
    await run_in_threadpool(_record_helper, request, computer, state)
    requests: list[dict] = []
    async with relay.waiting(identity, _client_ip(request), state) as waiter:
        outcome = await relay.wait_for_work(identity.computer_id, waiter, should_stop)
        if outcome in (relay_mod.HAS_WORK, relay_mod.ENDED_FORGOTTEN):
            # The key again, before anything is handed over: a revoke, a
            # re-key or a deleted account all end here, with the 401.
            try:
                await run_in_threadpool(_authenticate_briefly, request)
            except HTTPException:
                relay.forget(identity.computer_id)
                raise
        if outcome == relay_mod.HAS_WORK:
            requests = relay.take(identity.computer_id)
    if outcome == relay_mod.ENDED_STOPPING:
        return JSONResponse(
            {"detail": "The server is stopping. Try again shortly."},
            status_code=503,
            headers={"Retry-After": "5"},
        )
    if requests:
        logger.info(
            "handed %d request(s) to computer %r (id %d): %s",
            len(requests),
            identity.name,
            identity.computer_id,
            ", ".join(f"{r['kind']} {r['id']}" for r in requests),
        )
    # The libraries again, every answer: a library added or re-pointed
    # while the helper runs is noticed within one wait.
    return {
        "requests": requests,
        "wait": int(relay_mod.WAIT_SECONDS),
        "libraries": await run_in_threadpool(_server_libraries, request.app.state.config, request.url.hostname),
        # The download folder, on an admin's computer, every answer as the
        # libraries are.
        "downloads": await run_in_threadpool(
            _server_downloads, request.app.state.config, computer["role"], request.url.hostname
        ),
        # And the print folders, on everyone's.
        "prints": await run_in_threadpool(_server_prints, request.app.state.config, request.url.hostname),
        # Which slicers are ticked as tested, every answer as the libraries
        # are: the tray says "not yet tested" of the rest, the helper's own
        # platform's. A helper from before ignores it, and goes on with its
        # own list.
        "tested_slicers": await run_in_threadpool(
            _tested_slicers, request.app.state.config, helper_dist.platform_of(body.helper.platform)
        ),
        # What is running, as a stamp the helper compares and sends back
        # with its next wait.
        "activity": activity.running_stamp(request.app.state),
        # The helper this server offers for the helper's platform, every
        # answer, so a helper left running hears of a new build within one
        # wait, not at its next start. A helper from before reads it from
        # whoami, at its start.
        "helper": _offered(await run_in_threadpool(helper_dist.shipped, state.platform_name)),
    }


@router.post("/requests/{request_id}/result", status_code=204)
def report_result(
    request_id: str,
    body: ResultBody,
    computer: sqlite3.Row = Depends(require_computer),
    relay: Relay = Depends(get_relay),
):
    """What became of one request the helper was handed. Once only."""
    error = None
    if not body.ok:
        error = body.error if body.error in RESULT_ERRORS else "other"
    outcome = "unknown"
    if len(request_id) <= 64:
        outcome = relay.report_result(
            computer["computer_id"],
            request_id,
            body.ok,
            error,
            pairing.clean_text(body.detail, MAX_DETAIL_LENGTH),
        )
    if outcome == "unknown":
        return JSONResponse({"detail": "No such request is waiting for this computer's answer."}, status_code=404)
    if outcome == "already":
        return JSONResponse({"detail": "This request has already been answered."}, status_code=409)
    logger.info(
        "computer %r (id %d) answered request %s: %s",
        computer["computer_name"],
        computer["computer_id"],
        request_id,
        "ok" if body.ok else error,
    )
    return Response(status_code=204)


def _seconds_until(iso: str) -> int:
    return max(0, int((datetime.fromisoformat(iso) - datetime.now(timezone.utc)).total_seconds()))
