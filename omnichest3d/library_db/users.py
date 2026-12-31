"""Accounts, their sessions, and the computers paired to them.

Two stores that belong together: a session and a client computer are
both "somebody is allowed in", one for a browser and one for a program,
and both hang off a `users` row.
"""

from __future__ import annotations

import hashlib
import sqlite3



from omnichest3d.library_db.common import CLIENT_COMPUTER_NAME_MAX, _now_iso


def add_user(conn: sqlite3.Connection, display_name: str, role: str = "viewer") -> int:
    with conn:
        cur = conn.execute(
            "INSERT INTO users (display_name, role, created_at) VALUES (?, ?, ?)",
            (display_name, role, _now_iso()),
        )
        return cur.lastrowid


def list_users(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM users ORDER BY display_name").fetchall()


def get_user_id_by_name(conn: sqlite3.Connection, display_name: str) -> int | None:
    row = conn.execute("SELECT id FROM users WHERE display_name = ?", (display_name,)).fetchone()
    return row["id"] if row else None


def count_users(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def get_user_by_display_name(conn: sqlite3.Connection, display_name: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM users WHERE display_name = ?", (display_name,)).fetchone()


def set_user_password_hash(conn: sqlite3.Connection, user_id: int, password_hash: str) -> None:
    with conn:
        conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (password_hash, user_id))


def set_user_role(conn: sqlite3.Connection, user_id: int, role: str) -> None:
    with conn:
        conn.execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))


def rename_user(conn: sqlite3.Connection, user_id: int, display_name: str) -> None:
    """Changes the login name. Raises sqlite3.IntegrityError when the
    name is taken - display_name is UNIQUE COLLATE NOCASE, so "Kid" and
    "kid" collide, which is the same rule add_user answers to."""
    with conn:
        conn.execute("UPDATE users SET display_name = ? WHERE id = ?", (display_name, user_id))


def count_admins(conn: sqlite3.Connection, *, active_only: bool = True) -> int:
    """How many admins could sign in right now.

    `active_only` is the interesting default: counting every admin row
    would let an install be disabled into being unadministrable in two
    legal-looking steps - disable the other admin, then disable
    yourself.
    """
    where = "WHERE role = 'admin'" + (" AND status = 'active'" if active_only else "")
    return conn.execute(f"SELECT COUNT(*) FROM users {where}").fetchone()[0]


def first_active_admin_id(conn: sqlite3.Connection) -> int | None:
    """The account a run acts as when nobody is signed in, or None on an
    install that has no admin yet.

    Who authors a tag a run writes. A WebUI run has a session and uses it;
    this is the fallback for `python -m omnichest3d run`, which has no
    user at all.

    Lowest id, because more than one admin is ordinary - the live
    database has two - and "the admin" then needs a tiebreak that is the
    same answer every time. The lowest is the account the library was
    created with, which is the one a person means.

    It matters that this is never None in practice: `pack_tags.created_by`
    decides who may rename a tag while it is still its author's alone
    (tags.viewer_may_rename), so a NULL would leave a tag nobody could
    fix without adopting it first.
    """
    row = conn.execute(
        "SELECT id FROM users WHERE role = 'admin' AND status = 'active' ORDER BY id LIMIT 1"
    ).fetchone()
    return row[0] if row is not None else None


class LastAdminRefused(Exception):
    """Raised rather than leaving an install nobody can administer."""


def is_last_active_admin(conn: sqlite3.Connection, user_id: int) -> bool:
    """Whether disabling or deleting this account would leave no admin
    who can sign in.

    Called twice per action on purpose: once by the page, so a button
    that would be refused is never offered, and once inside the write's
    own transaction, where it is the guard rather than the courtesy.
    """
    row = conn.execute("SELECT role, status FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None or row["role"] != "admin" or row["status"] != "active":
        return False
    return count_admins(conn) <= 1


def set_user_status(conn: sqlite3.Connection, user_id: int, status: str) -> None:
    """Disables or re-enables an account, and closes every door in the
    same transaction when it is a disable.

    A disabled account keeps everything it owns - its tags, its marks, its
    wishlist, its computers' names - and loses only the ability to get in
    (ruling 3). Three deletions make that true rather than nominal:

    - its sessions, or it stays signed in for up to the 30-day lifetime;
    - its computers' keys, stamped rather than removed, so the list a
      viewer comes back to still reads "Living room PC";
    - its pending pairings, or a code typed in five minutes ago is still
      claimable by a helper afterwards.

    All four statements are one transaction on purpose: a disable that
    half-lands is a security bug, not an inconvenience. BEGIN IMMEDIATE
    for the same reason the schema ladder takes it: the last-admin check
    is a read that authorises a write, so the write lock is taken before
    the read rather than after it, and two admins disabling each other
    at the same instant cannot both pass.

    Raises LastAdminRefused, which rolls the block back untouched.
    """
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if status == "disabled" and is_last_active_admin(conn, user_id):
            raise LastAdminRefused("that is the last admin who can sign in")
        conn.execute("UPDATE users SET status = ? WHERE id = ?", (status, user_id))
        if status == "disabled":
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            conn.execute(
                "UPDATE client_computers SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
                (_now_iso(), user_id),
            )
            conn.execute("DELETE FROM computer_pairings WHERE approved_user_id = ?", (user_id,))


def delete_user(conn: sqlite3.Connection, user_id: int) -> bool:
    """Removes an account. Returns whether a row went, so a confirmation
    submitted twice does not report a second success.

    One statement, because every table that references users(id) already chose
    what happens: sessions, marks, computers, pairings and hidden tags
    cascade; `tags.created_by` and `pack_tags.created_by` are SET NULL, so the
    vocabulary survives the person, unowned.

    Raises LastAdminRefused, under the write lock, for the reason
    set_user_status does.
    """
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if is_last_active_admin(conn, user_id):
            raise LastAdminRefused("that is the last admin who can sign in")
        return conn.execute("DELETE FROM users WHERE id = ?", (user_id,)).rowcount > 0


def delete_other_sessions(conn: sqlite3.Connection, user_id: int, keep_token_hash: str | None = None) -> int:
    """Signs an account out everywhere except, optionally, one browser.

    What makes a password change mean something: a change that leaves
    the old sessions signed in has not done the thing the person asked
    for. `keep_token_hash` is the session doing the changing - an admin
    resetting somebody else's password passes None and ends all of them.
    """
    with conn:
        if keep_token_hash is None:
            return conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,)).rowcount
        return conn.execute(
            "DELETE FROM sessions WHERE user_id = ? AND token_hash <> ?", (user_id, keep_token_hash)
        ).rowcount


def account_contents(conn: sqlite3.Connection, user_id: int) -> dict[str, int]:
    """What deleting this account would take, and what it would leave.

    Queried rather than assumed, because the confirmation page states
    these as facts. `tags` and `tagged_packs` are the surviving half -
    they are counted so the page can say what STAYS, which is the part
    "delete this account" does not read as.
    """
    row = conn.execute(
        """
        SELECT
          (SELECT COUNT(*) FROM user_marks WHERE user_id = ?1 AND kind = 'favorite') AS favorites,
          (SELECT COUNT(*) FROM user_marks WHERE user_id = ?1 AND kind = 'wishlist') AS wishlist,
          (SELECT COUNT(*) FROM client_computers WHERE user_id = ?1) AS computers,
          (SELECT COUNT(*) FROM sessions WHERE user_id = ?1) AS sessions,
          (SELECT COUNT(*) FROM pack_tag_hidden WHERE user_id = ?1) AS hidden_tags,
          (SELECT COUNT(*) FROM tags WHERE created_by = ?1) AS tags,
          (SELECT COUNT(DISTINCT pack_id) FROM pack_tags WHERE created_by = ?1) AS tagged_packs
        """,
        (user_id,),
    ).fetchone()
    return dict(row)


def session_key(token: str) -> str:
    """What the database keeps of a session's token: its SHA-256 hex
    (schema 83), as it keeps a computer's key. The cookie signs its
    holder in for 30 days, and the database goes where the cookie must
    not: into copies, an Export, a share. The token is 32 random bytes,
    so a plain hash is enough: there is nothing to guess, as there is in
    a password."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(conn: sqlite3.Connection, token: str, user_id: int, expires_at: str) -> None:
    """A session for the cookie `token`, kept as its hash (session_key)."""
    with conn:
        conn.execute(
            "INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (session_key(token), user_id, _now_iso(), expires_at),
        )


def get_session_with_user(conn: sqlite3.Connection, token: str) -> sqlite3.Row | None:
    """The account behind a session cookie, or None. The row's
    `token_hash` names the session to the functions below, and to
    nothing outside the server.

    The status clause is belt and braces: set_user_status deletes the
    sessions of an account it disables, so there should be nothing here
    to reject. It closes the window where a login was already in flight,
    and it means a session that somehow survives is inert rather than
    privileged.
    """
    return conn.execute(
        """
        SELECT s.token_hash, s.user_id, s.expires_at, s.sort, u.display_name, u.role, u.pack_view, u.theme,
               u.date_format, u.filament_view, u.printer_view, u.printer_group, u.printer_time,
               u.setup_step
        FROM sessions s JOIN users u ON u.id = s.user_id
        WHERE s.token_hash = ? AND s.expires_at > ? AND u.status = 'active'
        """,
        (session_key(token), _now_iso()),
    ).fetchone()


#: The two ways the pack list can be drawn; NULL on the row is the first.
PACK_VIEWS = ("grid", "list")


def set_pack_view(conn: sqlite3.Connection, user_id: int, view: str) -> None:
    """How this ACCOUNT draws the pack list (schema 38). Kept on the user,
    not the session, unlike the sort beside it: a layout is a standing
    preference."""
    if view not in PACK_VIEWS:
        raise ValueError(f"no such pack view: {view!r}")
    with conn:
        conn.execute("UPDATE users SET pack_view = ? WHERE id = ?", (view, user_id))


#: The two ways the Filaments page can be drawn; NULL on the row is the
#: first.
FILAMENT_VIEWS = ("list", "colour")


def set_filament_view(conn: sqlite3.Connection, user_id: int, view: str) -> None:
    """How this ACCOUNT draws the Filaments page (schema 81): the List or
    By color family, kept as the pack list's layout is."""
    if view not in FILAMENT_VIEWS:
        raise ValueError(f"no such filament view: {view!r}")
    with conn:
        conn.execute("UPDATE users SET filament_view = ? WHERE id = ?", (view, user_id))


#: The two ways the Printers page can be drawn, and the two ways it writes
#: when a print ends; NULL on the row is the first of each.
PRINTER_VIEWS = ("cards", "list")
PRINTER_TIMES = ("left", "eta")


def set_printer_view(conn: sqlite3.Connection, user_id: int, view: str) -> None:
    """Whether this ACCOUNT's Printers page is cards or the List (schema
    89), kept as the pack list's layout is."""
    if view not in PRINTER_VIEWS:
        raise ValueError(f"no such printer view: {view!r}")
    with conn:
        conn.execute("UPDATE users SET printer_view = ? WHERE id = ?", (view, user_id))


def set_printer_time(conn: sqlite3.Connection, user_id: int, time: str) -> None:
    """Whether it writes the time left or the hour a print ends."""
    if time not in PRINTER_TIMES:
        raise ValueError(f"no such way to write a print's time: {time!r}")
    with conn:
        conn.execute("UPDATE users SET printer_time = ? WHERE id = ?", (time, user_id))


def set_printer_group(conn: sqlite3.Connection, user_id: int, group: str) -> None:
    """What it groups the printers by. Checked by the caller against
    webui/printer_list.py's list, as a theme is against its own."""
    with conn:
        conn.execute("UPDATE users SET printer_group = ? WHERE id = ?", (group, user_id))


def set_theme(conn: sqlite3.Connection, user_id: int, theme: str | None) -> None:
    """The theme this ACCOUNT's pages are drawn in (schema 63), None for
    *Same as this computer*. The name is checked by the caller against
    webui/themes.py's list, not here and not by the schema, so a theme
    added later needs no migration."""
    with conn:
        conn.execute("UPDATE users SET theme = ? WHERE id = ?", (theme, user_id))


def set_setup_step(conn: sqlite3.Connection, user_id: int, step: str | None) -> None:
    """The step of the setup wizard this account has reached (schema 100,
    webui/routes_setup.py); None once the setup is finished or canceled."""
    with conn:
        conn.execute("UPDATE users SET setup_step = ? WHERE id = ?", (step, user_id))


def set_date_format(conn: sqlite3.Connection, user_id: int, date_format: str | None) -> None:
    """How this ACCOUNT's pages write a date (schema 66), None for as the
    browser does. Checked by the caller against webui/date_formats.py's
    list, as a theme is."""
    with conn:
        conn.execute("UPDATE users SET date_format = ? WHERE id = ?", (date_format, user_id))


def set_session_sort(conn: sqlite3.Connection, token_hash: str, sort: str | None) -> None:
    """The pack list's order this session chose; None puts it back to the
    default. Lives and dies with the session row (schema 36)."""
    with conn:
        conn.execute("UPDATE sessions SET sort = ? WHERE token_hash = ?", (sort, token_hash))


def delete_session(conn: sqlite3.Connection, token_hash: str) -> None:
    with conn:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))


def delete_expired_sessions(conn: sqlite3.Connection) -> int:
    """Removes sessions past their expires_at, and returns how many.

    get_session_with_user has always filtered on expires_at, so an
    expired row was never usable - it was just never removed either, and
    SESSION_LIFETIME is 30 days. Called once at startup from
    webui/app.py's lifespan.

    Scale, so nobody reads more into this than it deserves: the real
    installation held 2 session rows, 0 of them expired, when this was
    written. It is tidiness, not a leak.
    """
    with conn:
        return conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (_now_iso(),)).rowcount


def delete_all_sessions(conn: sqlite3.Connection) -> int:
    """Signs everyone out, and returns how many sessions ended. Run on a
    restored database before anything reads it (database_restore.
    apply_pending): a copy made by an old version, or an Export, holds
    the sessions of its day, among them some ended since by signing out
    or by a password change."""
    with conn:
        return conn.execute("DELETE FROM sessions").rowcount


# --- client computers (architecture.md, "Client computers and API keys") ---

_CLIENT_COMPUTER_COLUMNS = """
    c.id, c.user_id, c.name, c.created_at, c.paired_at, c.last_seen_at,
    c.last_seen_ip, c.revoked_at, c.helper_version, c.helper_platform,
    c.helper_built_at, u.display_name AS owner_name, u.role AS owner_role
"""


def add_computer_pairing(
    conn: sqlite3.Connection,
    *,
    device_code_hash: str,
    user_code: str,
    computer_name: str,
    requested_ip: str | None,
    expires_at: str,
    max_pending: int,
) -> int | None:
    """Starts a pairing, or returns None when `max_pending` unexpired
    pairings already exist.

    The cap is global because the endpoint that calls this needs no login,
    and this project keeps no per-address state (architecture.md,
    "Passwords and sessions"). Expired rows are deleted first, in
    the same transaction, so the count is of live pairings only - and so
    the transaction's first statement is a write, which takes the write
    lock up front instead of failing on a stale read snapshot later.

    A user_code that collides with a live one raises IntegrityError; the
    caller draws a new code and tries again.
    """
    now = _now_iso()
    with conn:
        conn.execute("DELETE FROM computer_pairings WHERE expires_at <= ?", (now,))
        live = conn.execute("SELECT COUNT(*) FROM computer_pairings").fetchone()[0]
        if live >= max_pending:
            return None
        cur = conn.execute(
            """
            INSERT INTO computer_pairings
                (device_code_hash, user_code, computer_name, requested_ip, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (device_code_hash, user_code, computer_name, requested_ip, now, expires_at),
        )
        return cur.lastrowid


def delete_expired_computer_pairings(conn: sqlite3.Connection) -> int:
    """Removes pairings past their expires_at, and returns how many.
    Called at startup beside delete_expired_sessions."""
    with conn:
        return conn.execute("DELETE FROM computer_pairings WHERE expires_at <= ?", (_now_iso(),)).rowcount


def get_computer_pairing_by_user_code(conn: sqlite3.Connection, user_code: str) -> sqlite3.Row | None:
    """The unexpired pairing a user typed the code of, approved or not."""
    return conn.execute(
        "SELECT * FROM computer_pairings WHERE user_code = ? AND expires_at > ?",
        (user_code, _now_iso()),
    ).fetchone()


def get_computer_pairing_by_device_code(conn: sqlite3.Connection, device_code_hash: str) -> sqlite3.Row | None:
    """The unexpired pairing a helper is polling for, approved or not."""
    return conn.execute(
        "SELECT * FROM computer_pairings WHERE device_code_hash = ? AND expires_at > ?",
        (device_code_hash, _now_iso()),
    ).fetchone()


def approve_computer_pairing(
    conn: sqlite3.Connection,
    user_code: str,
    user_id: int,
    replace_computer_id: int | None = None,
) -> sqlite3.Row | None:
    """Approves a live, not-yet-approved pairing on behalf of `user_id`,
    optionally naming the client_computers entry its key will overwrite.

    Returns None when there was nothing to approve - unknown, expired, or
    already approved - so of two simultaneous approvals only the first
    takes. Whether `user_id` may overwrite `replace_computer_id` is the
    caller's check; a replace id that no longer exists raises
    IntegrityError through its foreign key.
    """
    with conn:
        rows = conn.execute(
            """
            UPDATE computer_pairings SET approved_user_id = ?, replace_computer_id = ?
            WHERE user_code = ? AND approved_user_id IS NULL AND expires_at > ?
            RETURNING id, computer_name, replace_computer_id
            """,
            (user_id, replace_computer_id, user_code, _now_iso()),
        ).fetchall()
    return rows[0] if rows else None


def _free_computer_name(conn: sqlite3.Connection, user_id: int, name: str) -> str:
    """`name`, or `name (2)`, `name (3)`... - the first one this account
    does not already use, within CLIENT_COMPUTER_NAME_MAX.

    Python's casefold() is compared rather than asking SQLite, because it
    folds a superset of what NOCASE folds (NOCASE only folds ASCII): a
    name this considers free can therefore never trip UNIQUE(user_id,
    name). At worst it adds a suffix NOCASE would not have needed.
    """
    taken = {
        row[0].casefold() for row in conn.execute("SELECT name FROM client_computers WHERE user_id = ?", (user_id,))
    }
    if name.casefold() not in taken:
        return name
    number = 2
    while True:
        suffix = f" ({number})"
        candidate = name[: CLIENT_COMPUTER_NAME_MAX - len(suffix)].rstrip() + suffix
        if candidate.casefold() not in taken:
            return candidate
        number += 1


def claim_computer_pairing(conn: sqlite3.Connection, device_code_hash: str, key_hash: str) -> sqlite3.Row | None:
    """Turns an approved pairing into a working key, once.

    The DELETE comes first and decides everything: whichever caller
    deletes the row gets the key, and a replayed or racing poll finds
    nothing and gets None. That makes a device code single-use. Then,
    in the same transaction, either the chosen entry is re-keyed - it
    keeps its owner and name, and its old key stops matching - or a new
    entry is created for the approving user under a free name.

    Re-keying clears `revoked_at`, which is how a computer revoked by a
    disabled account comes back: pairing again is the only way it does
    (ruling 5).

    Returns the same row get_client_computer_by_key_hash does, or None.
    """
    with conn:
        claimed = conn.execute(
            """
            DELETE FROM computer_pairings
            WHERE device_code_hash = ? AND approved_user_id IS NOT NULL AND expires_at > ?
            RETURNING computer_name, approved_user_id, replace_computer_id
            """,
            (device_code_hash, _now_iso()),
        ).fetchall()
        if not claimed:
            return None
        pairing = claimed[0]
        now = _now_iso()
        if pairing["replace_computer_id"] is not None:
            updated = conn.execute(
                """
                UPDATE client_computers
                SET key_hash = ?, paired_at = ?, last_seen_at = NULL, last_seen_ip = NULL,
                    revoked_at = NULL
                WHERE id = ?
                """,
                (key_hash, now, pairing["replace_computer_id"]),
            ).rowcount
            if not updated:
                # Unreachable while foreign keys are on: revoking the
                # target cascades this pairing away before it can be
                # claimed. The pairing is spent either way.
                return None
        else:
            name = _free_computer_name(conn, pairing["approved_user_id"], pairing["computer_name"])
            conn.execute(
                """
                INSERT INTO client_computers (user_id, name, key_hash, created_at, paired_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (pairing["approved_user_id"], name, key_hash, now, now),
            )
    return get_client_computer_by_key_hash(conn, key_hash)


def list_pending_computer_pairings(conn: sqlite3.Connection, user_id: int) -> list[sqlite3.Row]:
    """Pairings this user approved whose helper has not collected its key
    yet, with the name of the entry each will overwrite, if any."""
    return conn.execute(
        """
        SELECT p.id, p.computer_name, p.expires_at, p.replace_computer_id,
               c.name AS replace_name, u.display_name AS replace_owner
        FROM computer_pairings p
        LEFT JOIN client_computers c ON c.id = p.replace_computer_id
        LEFT JOIN users u ON u.id = c.user_id
        WHERE p.approved_user_id = ? AND p.expires_at > ?
        ORDER BY p.created_at
        """,
        (user_id, _now_iso()),
    ).fetchall()


def get_client_computer(conn: sqlite3.Connection, computer_id: int) -> sqlite3.Row | None:
    return conn.execute(
        f"""
        SELECT {_CLIENT_COMPUTER_COLUMNS}
        FROM client_computers c JOIN users u ON u.id = c.user_id
        WHERE c.id = ?
        """,
        (computer_id,),
    ).fetchone()


def get_client_computer_by_key_hash(conn: sqlite3.Connection, key_hash: str) -> sqlite3.Row | None:
    """The computer a helper's key belongs to, joined to its owner.

    Shaped like get_session_with_user's row (user_id, display_name, role) so
    code written against a session - deps.sees_hidden, for one - works on it
    unchanged. The role is read live, so a role change applies to the
    account's computers at once.

    The other two clauses are for a disabled account: when the account is
    disabled, the key still exists in the helper's config file and matches
    nothing. key_hash itself is never altered - revoked_at is the only thing
    consulted.
    """
    return conn.execute(
        """
        SELECT c.id AS computer_id, c.name AS computer_name, c.user_id,
               c.last_seen_at, c.last_seen_ip, c.helper_version, c.helper_platform,
               c.helper_built_at, u.display_name, u.role
        FROM client_computers c JOIN users u ON u.id = c.user_id
        WHERE c.key_hash = ? AND c.revoked_at IS NULL AND u.status = 'active'
        """,
        (key_hash,),
    ).fetchone()


def list_client_computers(conn: sqlite3.Connection, user_id: int | None = None) -> list[sqlite3.Row]:
    """One account's computers, or every account's when `user_id` is None."""
    where, params = ("WHERE c.user_id = ?", (user_id,)) if user_id is not None else ("", ())
    return conn.execute(
        f"""
        SELECT {_CLIENT_COMPUTER_COLUMNS}
        FROM client_computers c JOIN users u ON u.id = c.user_id
        {where}
        ORDER BY u.display_name COLLATE NOCASE, c.name
        """,
        params,
    ).fetchall()


def tested_slicers(conn: sqlite3.Connection, platform: str = "windows") -> frozenset[str]:
    """The ids of the slicers ticked as tested on the Computers page for one
    platform's helpers (schema 73; per platform since schema 76): for
    the whole server, every computer on that platform."""
    return frozenset(
        row[0] for row in conn.execute("SELECT slicer_id FROM tested_slicers WHERE platform = ?", (platform,))
    )


def mark_slicer_tested(
    conn: sqlite3.Connection, slicer_id: str, tested: bool, user_id: int | None, platform: str = "windows"
) -> None:
    """Tick `slicer_id` as tested on `platform`, by `user_id`, or take the
    tick off."""
    with conn:
        if tested:
            conn.execute(
                "INSERT INTO tested_slicers (slicer_id, platform, marked_at, marked_by) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (slicer_id, platform) DO NOTHING",
                (slicer_id, platform, _now_iso(), user_id),
            )
        else:
            conn.execute("DELETE FROM tested_slicers WHERE slicer_id = ? AND platform = ?", (slicer_id, platform))


def find_same_named_computers(conn: sqlite3.Connection, name: str, user_id: int | None) -> list[sqlite3.Row]:
    """Entries called `name` (ignoring ASCII case, as the column does):
    one account's, or every account's when `user_id` is None - the
    candidates a re-pairing may overwrite."""
    where, params = ("AND c.user_id = ?", (name, user_id)) if user_id is not None else ("", (name,))
    return conn.execute(
        f"""
        SELECT {_CLIENT_COMPUTER_COLUMNS}
        FROM client_computers c JOIN users u ON u.id = c.user_id
        WHERE c.name = ? {where}
        ORDER BY u.display_name COLLATE NOCASE
        """,
        params,
    ).fetchall()


def set_client_computer_name(conn: sqlite3.Connection, computer_id: int, name: str) -> None:
    """Renames an entry. Raises IntegrityError when its owner already has
    a computer by that name."""
    with conn:
        conn.execute("UPDATE client_computers SET name = ? WHERE id = ?", (name, computer_id))


def mark_client_computer_seen(
    conn: sqlite3.Connection, computer_id: int, ip: str | None, *, unless_seen_since: str
) -> bool:
    """Records a helper's visit, unless it was already recorded after
    `unless_seen_since` from the same address. Returns whether a row was
    written. deps.require_computer checks the same condition before
    calling, so a visit that changes nothing never takes the write lock."""
    with conn:
        return (
            conn.execute(
                """
                UPDATE client_computers SET last_seen_at = ?, last_seen_ip = ?
                WHERE id = ? AND (last_seen_at IS NULL OR last_seen_at < ? OR last_seen_ip IS NOT ?)
                """,
                (_now_iso(), ip, computer_id, unless_seen_since, ip),
            ).rowcount
            > 0
        )


def set_client_computer_helper(
    conn: sqlite3.Connection, computer_id: int, *, version: str, platform: str, built_at: str
) -> bool:
    """Records the helper a computer's wait says it runs. Returns whether
    a row was written: the wait asks only when what it was told differs
    from the row, so a wait that changes nothing never takes the write
    lock."""
    with conn:
        return (
            conn.execute(
                """
                UPDATE client_computers SET helper_version = ?, helper_platform = ?, helper_built_at = ?
                WHERE id = ? AND (helper_version IS NOT ? OR helper_platform IS NOT ? OR helper_built_at IS NOT ?)
                """,
                (version, platform, built_at, computer_id, version, platform, built_at),
            ).rowcount
            > 0
        )


def delete_client_computer(conn: sqlite3.Connection, computer_id: int) -> bool:
    """Revokes a computer: its key stops working at once, and any pairing
    waiting to overwrite it goes too."""
    with conn:
        return conn.execute("DELETE FROM client_computers WHERE id = ?", (computer_id,)).rowcount > 0
