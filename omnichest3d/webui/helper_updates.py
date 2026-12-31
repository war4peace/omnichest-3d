"""Which computers run an older helper than this server offers.

Each computer's wait says which helper it runs, and routes_helper_api
keeps the last one said on the computer's row (schema 77), so a computer
whose helper is not running is still known. A helper is older by
helper_dist.is_older, the helper installer's own rule, against the build
this server offers for its platform.

Told in two places on the pages: the Computers page marks each computer's
line, and a bell in the top bar of every page lists them while there are
any: one's own computers, and an admin's every account's. The bell rides
on the progress control's poll, so it comes and goes without a reload.
The tray says so on the computer itself.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from omnichest3d import library_db
from omnichest3d.webui import helper_dist
from omnichest3d.webui.helper_dist import Shipped

logger = logging.getLogger(__name__)

#: How long the bell waits for the database before it is left out. A
#: read in WAL mode waits for no writer, so this is a bound, not a delay.
_READ_TIMEOUT_SECONDS = 0.5


@dataclass(frozen=True)
class Outdated:
    """A computer whose helper is older than the one offered for it."""

    computer_id: int
    name: str
    owner_id: int
    owner_name: str
    version: str
    offered: Shipped


def builds(directory: Path | None = None) -> dict[str, Shipped]:
    """The helper this server offers for each platform it has one for."""
    return {found.platform: found for found in helper_dist.all_shipped(directory=directory)}


def offered_for(version: str, platform: str, built_at: str, offered: dict[str, Shipped]) -> Shipped | None:
    """The build to offer a helper that says it runs `version` on
    `platform`, built at `built_at`: its platform's, when that one is
    newer, and otherwise None."""
    build = offered.get(helper_dist.platform_of(platform))
    if build is not None and helper_dist.is_older(version or "", built_at or "", build):
        return build
    return None


def outdated(conn: sqlite3.Connection, user_id: int | None = None, *, directory: Path | None = None) -> list[Outdated]:
    """Every computer of the account `user_id`, or of every account when
    it is None, whose helper was last seen older than the build this
    server offers for it. A computer that no longer works (revoked) and
    one not seen since its helper was first recorded are left out."""
    offered = builds(directory)
    if not offered:
        return []
    found = []
    for row in library_db.list_client_computers(conn, user_id):
        if row["revoked_at"] is not None or not row["helper_version"]:
            continue
        build = offered_for(row["helper_version"], row["helper_platform"], row["helper_built_at"], offered)
        if build is not None:
            found.append(
                Outdated(
                    computer_id=row["id"],
                    name=row["name"],
                    owner_id=row["user_id"],
                    owner_name=row["owner_name"],
                    version=row["helper_version"],
                    offered=build,
                )
            )
    return found


def for_bell(database_path: Path, user_id: int, *, every_account: bool = False) -> list[Outdated]:
    """outdated() for the bell (templating.py): the account `user_id`'s
    computers, or every account's for an admin, one's own first. On a
    read-only connection of its own, which creates nothing and waits at
    most a moment, since a page is never refused or held up for it; it
    costs under a millisecond, so the bar's poll asks it afresh each
    time. A database that cannot answer rings no bell."""
    try:
        conn = sqlite3.connect(
            library_db.db_path(database_path).absolute().as_uri() + "?mode=ro",
            uri=True,
            timeout=_READ_TIMEOUT_SECONDS,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
    except sqlite3.Error as exc:
        logger.debug("the outdated helpers could not be read: %s", exc)
        return []
    try:
        found = outdated(conn, None if every_account else user_id)
    except sqlite3.Error as exc:
        logger.debug("the outdated helpers could not be read: %s", exc)
        return []
    finally:
        conn.close()
    return sorted(found, key=lambda o: o.owner_id != user_id)
