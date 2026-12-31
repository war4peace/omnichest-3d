"""The setup wizard: what a new install is asked, a step at a time, from
the admin account to the first library.

The first step is routes_auth's `/setup`, for which no account is there
yet. The rest are here, one address a step (`/setup/{step}`), and the steps
they share with *With the wizard…* are webui/new_library_pages.py's.

**Each step is saved as it is left**, by any of its buttons: into Settings,
the account's theme, or the accounts. Only what was changed is written, so
a choice left alone stays at its default.

**The step reached is the account's** (`users.setup_step`, schema 100). It
is set as the first admin account is made, and `/`, where a login leads,
goes there until the setup is finished or canceled; so a restart, or a
browser closed, loses nothing. An account without it is never sent here.

**Opened again from Settings**, the wizard keeps no place: every step can
be gone to, the top bar is there, and leaving it is all there is to it.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from omnichest3d import (
    appdata,
    database_copies,
    deletions,
    library_db,
    library_folders,
    new_libraries,
    settings,
    share_address,
)
from omnichest3d.config import Config
from omnichest3d.webui import library_looks, new_library_pages, themes
from omnichest3d.webui.auth import (
    MAX_PASSWORD_BYTES,
    MIN_PASSWORD_LENGTH,
    display_name_problem,
    hash_password,
    password_too_long,
)
from omnichest3d.webui.deps import get_config, get_db, get_library_lock, get_pipeline_jobs, require_admin
from omnichest3d.webui.forms import FormRoute
from omnichest3d.webui.library_lock import LibraryLock
from omnichest3d.webui.pipeline_jobs import PipelineJobRunner
from omnichest3d.webui.routes_admin_libraries import (
    Checked,
    add_in_one,
    check_folder,
    fields_posted,
    found_context,
)
from omnichest3d.webui.routes_admin_settings import after_saving
from omnichest3d.webui.templating import render

router = APIRouter(route_class=FormRoute)

#: Where a setup left before its last step goes: the way to add a library.
AFTER = "/admin/libraries/add"
#: Where the Docker template maps the libraries.
LIBRARIES = "/libraries"


def _setting_up(session) -> bool:
    """Whether this admin is in the middle of the first setup."""
    return session["setup_step"] is not None


def _steps(session) -> tuple[new_library_pages.Step, ...]:
    return new_library_pages.setup_steps(monitors=library_looks.looks_here(), first=_setting_up(session))


def _reached(session, steps) -> int:
    """How far the wizard may be gone through: the step reached, or, open
    again, all of it. A step this install no longer has counts as the
    first."""
    if not _setting_up(session):
        return len(steps) - 1
    return next((n for n, step in enumerate(steps) if step.key == session["setup_step"]), 1)


def _place(session, key: str) -> tuple[tuple[new_library_pages.Step, ...], int]:
    """The steps, and which of them `key` names. The admin account is made
    once, and is no page here."""
    steps = _steps(session)
    at = next((n for n, step in enumerate(steps) if step.key == key), 0)
    if not at:
        raise HTTPException(status_code=404)
    return steps, at


def _page(
    request: Request,
    session,
    config: Config,
    conn: sqlite3.Connection,
    steps,
    at: int,
    *,
    status_code: int = 200,
    **said,
) -> Response:
    """One step, with what `said` adds: a refusal, and what was typed."""
    step = steps[at]
    chosen = new_libraries.choices(conn)
    context = _CONTEXTS.get(step.key, lambda *_: {})(config, conn, session)
    if step.key == new_library_pages.LIBRARY.key:
        checked = said.pop("checked", None)
        context = {**context, **found_context(conn, config, checked, chosen)}
        if context["found"] is not None:
            context["above_at"] = f"/setup/{step.key}?{urlencode({'path': context['found'].above})}"
    return render(
        request,
        "setup_wizard.html",
        {
            **new_library_pages.naming_rules(chosen.rules, on=chosen.rename_packs),
            **new_library_pages.cleanup_steps(chosen.cleanup, chosen.modelless),
            "chosen": chosen,
            "read_only": False,
            "in_setup": True,
            "in_wizard": True,
            **context,
            "steps": steps,
            "at": at,
            "step": step,
            "reached": _reached(session, steps),
            "setting_up": _setting_up(session),
            "user": session,
            **said,
        },
        status_code=status_code,
    )


# --- what each step shows ---


def _users_shown(config: Config, conn: sqlite3.Connection, session) -> dict:
    """The other accounts. One is taken off here only while the tool is
    being set up and while nothing is that account's: Admin / Users says
    what would go with it."""
    return {
        "accounts": [
            {
                "id": account["id"],
                "name": account["display_name"],
                "role": account["role"],
                "removable": _setting_up(session) and _untouched(conn, account["id"]),
            }
            for account in library_db.list_users(conn)
            if account["id"] != session["user_id"]
        ]
    }


def _untouched(conn: sqlite3.Connection, user_id: int) -> bool:
    return not any(library_db.account_contents(conn, user_id).values())


def _free(path: Path) -> str:
    try:
        return appdata.size_said(database_copies.free_in(path))
    except OSError:
        return ""


def _folder_problem(path: Path, *, made: bool) -> str:
    """Why the tool cannot use the folder, or "". `made`: the tool makes
    it when it is not there, so the folder it would be made in is asked."""
    if share_address.inside_no_mapping(path):
        return "Not mapped: this folder is inside the container, and its files are lost at the next update"
    try:
        there = database_copies.existing_folder(path) if made else path
        if not there.is_dir():
            return "This folder does not exist"
    except OSError as exc:
        return f"This folder cannot be read: {exc.strerror or exc}"
    if not os.access(there, os.R_OK | os.W_OK | os.X_OK):
        return "The tool cannot write to this folder"
    return ""


def _too_full(config: Config) -> str:
    """Why nothing is unpacked in a folder the tool can write, or "": less
    is free than a run and the Archives step always leave
    (`archives_action._room`, the planner's free-space guard)."""
    floor = int(config.free_space_floor_gb * 1024**3)
    try:
        if database_copies.free_in(config.stl_tmp_path) > floor:
            return ""
    except OSError:
        return ""
    return f"Not enough free space: the tool unpacks archives only if {appdata.size_said(floor)} stays free"


def _folders_shown(config: Config, conn: sqlite3.Connection, session) -> dict:
    external = database_copies.external_state(config)
    rows = [
        {
            "name": name,
            "help": help,
            "path": str(path),
            "free": _free(path),
            "problem": _folder_problem(path, made=made),
        }
        for name, help, path, made in (
            (
                "Downloads",
                "New downloads go into this folder. The tool unpacks a download and files the models in a library. "
                "A download is deleted after all of its models are filed.",
                config.stl_dl_path,
                False,
            ),
            (
                "Unpacking",
                "Archives are unpacked in this folder before the models are filed in a library.",
                config.stl_tmp_path,
                True,
            ),
            ("Backups", "The daily backups of the database.", config.backup_path, True),
        )
    ]
    unpacking = rows[1]
    unpacking["problem"] = unpacking["problem"] or _too_full(config)
    rows.append(
        {
            "name": "External backups",
            "help": "A second place for the backups, such as another server.",
            "path": str(external.path) if external is not None else "",
            "free": _free(external.path) if external is not None and external.ok else "",
            "problem": external.why or "" if external is not None else "",
        }
    )
    return {"folder_rows": rows, "in_a_container": share_address.in_a_container()}


def _libraries_there(conn: sqlite3.Connection) -> list[library_folders.LibraryFolder]:
    return [one for one in library_folders.folders(conn) if one.set_aside_at is None and one.path.is_dir()]


def _monitoring_shown(config: Config, conn: sqlite3.Connection, session) -> dict:
    """The folders libraries are in or can be added from: those on the
    list, and what is mapped at /libraries and under it. Whether a change
    there is reported depends on the mount alone."""
    listed = [str(library.path) for library in _libraries_there(conn)]
    mapped = [
        point
        for point in share_address.mounted_in(LIBRARIES)
        if not any(path == point or path.startswith(point + "/") for path in listed)
    ]
    folders = [{"path": path, "elsewhere": share_address.on_another_computer(path)} for path in (*listed, *mapped)]
    return {
        "folders": folders,
        "can_monitor": not folders or not all(folder["elsewhere"] for folder in folders),
        "for_new_libraries": True,
    }


def _backups_shown(config: Config, conn: sqlite3.Connection, session) -> dict:
    hour = settings.saved_or_default(conn, settings.DATABASE_BACKUP_HOUR)
    shown = settings.value_when_on(settings.DATABASE_BACKUP_HOUR, config, conn)
    return {
        "daily_on": hour != settings.BACKUP_OFF,
        "hours": [(settings.backup_hour_text(h), h == shown) for h in range(24)],
        "external": database_copies.external_state(config),
        "external_on": settings.saved_or_default(conn, settings.EXTERNAL_DAILY),
        "external_step": next(
            n for n, step in enumerate(_steps(session), 1) if step is new_library_pages.FOLDERS
        ),
        "kept": settings.saved_or_default(conn, settings.DATABASE_COPIES_KEPT),
    }


def _library_shown(config: Config, conn: sqlite3.Connection, session) -> dict:
    """A library the template names and nothing has read is offered in the
    box, to be checked."""
    waiting = (
        library.path
        for library in _libraries_there(conn)
        if library_folders.never_read_at(conn, str(library.path)) is not None
    )
    return {"suggested": str(next(waiting, ""))}


_CONTEXTS = {
    new_library_pages.USERS.key: _users_shown,
    new_library_pages.FOLDERS.key: _folders_shown,
    new_library_pages.COVERS.key: lambda config, conn, session: {
        "video_covers": settings.saved_or_default(conn, settings.PREFER_VIDEO_COVER)
    },
    new_library_pages.MONITORING.key: _monitoring_shown,
    new_library_pages.BACKUPS.key: _backups_shown,
    new_library_pages.LIBRARY.key: _library_shown,
}


# --- what each step saves ---


class _Refused(Exception):
    """A step not saved: the sentence, and what was typed, for its page."""

    def __init__(self, sentence: str, **typed) -> None:
        super().__init__(sentence)
        self.typed = typed


def _last(fields: list[tuple[str, str]], name: str) -> str | None:
    """The last value sent as `name`: a check box sends "off" before its
    own "on"."""
    return next((value for sent, value in reversed(fields) if sent == name), None)


def _save_theme(request, session, config, conn, fields) -> None:
    theme = _last(fields, "theme")
    if theme is None:
        return
    if not themes.is_theme(theme):
        raise HTTPException(status_code=400, detail="No such theme.")
    library_db.set_theme(conn, session["user_id"], themes.stored(theme))


def _save_user(request, session, config, conn, fields) -> None:
    """The account typed, if one is: Next with the boxes empty adds
    none. *Add account* asks for one."""
    name, password = (_last(fields, "display_name") or "").strip(), _last(fields, "password") or ""
    role = _last(fields, "role") or "viewer"
    if not name and not password and _last(fields, "go") != new_library_pages.USERS.key:
        return
    if (problem := display_name_problem(name)) is None:
        if len(password) < MIN_PASSWORD_LENGTH:
            problem = f"The password must be at least {MIN_PASSWORD_LENGTH} characters."
        elif password_too_long(password):
            problem = f"The password must be at most {MAX_PASSWORD_BYTES} bytes."
        elif role not in ("admin", "viewer"):
            problem = "Invalid role."
    if problem is None:
        try:
            user_id = library_db.add_user(conn, name, role=role)
        except sqlite3.IntegrityError:
            problem = f"An account named “{name}” already exists."
        else:
            library_db.set_user_password_hash(conn, user_id, hash_password(password))
    if problem is not None:
        raise _Refused(problem, typed_name=name, typed_role=role)


def _save_choices(request, session, config, conn, fields) -> None:
    try:
        new_library_pages.save(conn, fields, user_id=session["user_id"])
        _save_setting(request, session, config, conn, settings.PREFER_VIDEO_COVER, _last(fields, "video"))
    except settings.SettingRefused as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


def _save_setting(request, session, config, conn, setting: settings.Setting, text: str | None) -> None:
    """One setting, if it was sent and is not in force already."""
    if text is None or setting.parse(text) == settings.saved_or_default(conn, setting):
        return
    settings.save(conn, setting, text, user_id=session["user_id"])
    after_saving(request, setting, session, config, conn)


def _save_backups(request, session, config, conn, fields) -> None:
    hour = _last(fields, "hour")
    if _last(fields, "daily") == "off":
        # The hour chosen is kept for when the box is checked again.
        if hour is not None and settings.saved_or_default(conn, settings.DATABASE_BACKUP_HOUR) != settings.BACKUP_OFF:
            _save_backup_setting(request, session, config, conn, settings.DATABASE_BACKUP_HOUR, hour)
        hour = "off"
    _save_backup_setting(request, session, config, conn, settings.DATABASE_BACKUP_HOUR, hour)
    _save_backup_setting(request, session, config, conn, settings.EXTERNAL_DAILY, _last(fields, "external"))
    kept = _last(fields, "kept")
    try:
        _save_setting(request, session, config, conn, settings.DATABASE_COPIES_KEPT, kept)
    except settings.SettingRefused as exc:
        raise _Refused(str(exc), kept=kept) from None


def _save_backup_setting(request, session, config, conn, setting, text) -> None:
    try:
        _save_setting(request, session, config, conn, setting, text)
    except settings.SettingRefused as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


_SAVES = {
    new_library_pages.THEME.key: _save_theme,
    new_library_pages.USERS.key: _save_user,
    new_library_pages.COVERS.key: _save_choices,
    new_library_pages.NAMES.key: _save_choices,
    new_library_pages.CLEANUP.key: _save_choices,
    new_library_pages.MONITORING.key: _save_choices,
    new_library_pages.BACKUPS.key: _save_backups,
}


# --- the pages ---


@router.get("/setup/cancel")
def confirm_cancel(request: Request, step: str = "", session=Depends(require_admin)):
    """*Cancel configuration*'s question: a pop-up, and without JavaScript
    a page."""
    steps = _steps(session)
    back = step if step in {one.key for one in steps[1:]} else steps[_reached(session, steps)].key
    template = "partials/setup_cancel.html" if request.headers.get("hx-request") else "setup_cancel.html"
    return render(request, template, {"back": f"/setup/{back}", "setting_up": True, "user": session})


@router.post("/setup/cancel")
def cancel_setup(session=Depends(require_admin), conn: sqlite3.Connection = Depends(get_db)):
    """The setup is over: what was saved stays, and the rest is at its
    defaults. *Finish without a library* is the same press."""
    library_db.set_setup_step(conn, session["user_id"], None)
    return RedirectResponse(AFTER, status_code=303)


@router.post("/setup/users/{user_id}/remove")
def remove_account(user_id: int, session=Depends(require_admin), conn: sqlite3.Connection = Depends(get_db)):
    """An account made a moment ago, taken off again. One that has
    anything of its own is deleted under Admin / Users, which says what
    goes with it."""
    account = next((one for one in library_db.list_users(conn) if one["id"] == user_id), None)
    if account is not None:
        if not _setting_up(session) or user_id == session["user_id"] or not _untouched(conn, user_id):
            raise HTTPException(status_code=400, detail="This account is deleted under Admin / Users.")
        if library_db.delete_user(conn, user_id):
            deletions.log.info(
                "%s deleted the %s account “%s” (user %d), made during the setup",
                session["display_name"], account["role"], account["display_name"], user_id,
            )
    return RedirectResponse(f"/setup/{new_library_pages.USERS.key}", status_code=303)


@router.post("/setup/library/check")
def check_first_library(path: str = Form(""), session=Depends(require_admin)):
    """Browse…'s *Use this folder* (webui/routes_folders.py)."""
    return RedirectResponse(f"/setup/library?{urlencode({'path': path})}", status_code=303)


@router.post("/setup/library/add")
def add_first_library(
    request: Request,
    path: str = Form(""),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
    jobs: PipelineJobRunner = Depends(get_pipeline_jobs),
    lock: LibraryLock = Depends(get_library_lock),
):
    """The last step's *Add library*: added as Settings has it by now, and
    the setup is finished."""
    added = add_in_one(request, session, config, conn, jobs, lock, path, new_libraries.choices(conn))
    if isinstance(added, library_folders.LibraryFolder):
        library_db.set_setup_step(conn, session["user_id"], None)
        return RedirectResponse(f"/admin/libraries?library={added.id}", status_code=303)
    checked, notice = added
    steps = _steps(session)
    return _page(
        request, session, config, conn, steps, len(steps) - 1, checked=checked, busy_notice=notice
    )


@router.get("/setup/{step}")
def setup_step(
    request: Request,
    step: str,
    path: str | None = None,
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
):
    """A step's page. One not reached yet leads to the one that is.
    `path` is the last step's: the folder to check."""
    steps, at = _place(session, step)
    reached = _reached(session, steps)
    if at > reached:
        return RedirectResponse(f"/setup/{steps[reached].key}", status_code=303)
    said: dict[str, Checked] = {}
    if at == len(steps) - 1 and path is not None:
        said["checked"] = check_folder(conn, config, path)
    return _page(request, session, config, conn, steps, at, **said)


@router.post("/setup/{step}")
def leave_step(
    request: Request,
    step: str,
    go: str = Form(""),
    fields: list[tuple[str, str]] = Depends(fields_posted),
    session=Depends(require_admin),
    config: Config = Depends(get_config),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Any of a step's buttons: the step is saved, and then the one `go`
    names is shown, which is the next one or one reached before. What a
    step refuses holds up the way on, not the way back."""
    steps, at = _place(session, step)
    to = next((n for n, one in enumerate(steps) if n and one.key == go), 0)
    reached = max(at, _reached(session, steps))
    if not to or to > reached + 1:
        raise HTTPException(status_code=404)
    try:
        _SAVES.get(step, lambda *_: None)(request, session, config, conn, fields)
    except _Refused as refused:
        if to >= at:
            return _page(
                request, session, config, conn, steps, at, status_code=400, error=str(refused), **refused.typed
            )
    if _setting_up(session) and to > _reached(session, steps):
        library_db.set_setup_step(conn, session["user_id"], steps[to].key)
    return RedirectResponse(f"/setup/{steps[to].key}", status_code=303)
