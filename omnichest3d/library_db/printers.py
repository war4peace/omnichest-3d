"""Printers: the rows the WebUI edits, and what Moonraker is asked
through.

One writer per column, so two admin tabs cannot undo each other's edits.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Collection, Iterable, Mapping

from omnichest3d.library_db.common import _now_iso


#: Every technology a printer can have, as `printers.printer_type` keeps
#: it, with the name the pages give it, in the order Admin → Settings
#: lists them. Which of them a printer's box offers is that page's
#: (settings.PRINTER_TECHNOLOGIES); this is what the database takes, so a
#: printer keeps one that is no longer offered. A model's own technology
#: (`print_technology`) is another column, and stays FDM or resin.
PRINTER_TYPE_NAMES = {
    "fdm": "FDM",
    "resin": "Resin",
    "sls": "SLS",
    "metal": "Metal",
    "laser": "Laser",
    "cnc": "CNC",
    "cutter": "Cutter",
    "other": "Other",
}
PRINTER_TYPES = tuple(PRINTER_TYPE_NAMES)

#: The two states a printer has (architecture.md, "A retired printer's
#: prints"). A retired one is never contacted and keeps its prints.
IN_USE, RETIRED = "in_use", "retired"
PRINTER_STATUSES = (IN_USE, RETIRED)

#: The rack a printer is in when nobody says: a rack is not optional, and
#: one printer on a table is in the first.
FIRST_RACK = "1"


def add_printer(
    conn: sqlite3.Connection,
    name: str,
    printer_type: str,
    *,
    area: str | None = None,
    rack: str = FIRST_RACK,
    brand: str | None = None,
    model: str | None = None,
    purpose: str | None = None,
    volume_x_mm: float | None = None,
    volume_y_mm: float | None = None,
    volume_z_mm: float | None = None,
    moonraker_url: str | None = None,
    moonraker_key: str | None = None,
) -> int:
    """Raises sqlite3.IntegrityError when another printer has that name,
    and ValueError for a technology there is not, or no rack."""
    _known_type(printer_type)
    if not rack:
        raise ValueError("a printer is always in a rack")
    with conn:
        cur = conn.execute(
            """
            INSERT INTO printers (name, printer_type, area, rack, brand, model, purpose,
                                  volume_x_mm, volume_y_mm, volume_z_mm, moonraker_url, moonraker_key, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                name, printer_type, area, rack, brand, model, purpose,
                volume_x_mm, volume_y_mm, volume_z_mm, moonraker_url, moonraker_key, _now_iso(),
            ),
        )
        return cur.lastrowid


def _known_type(printer_type: str) -> None:
    if printer_type not in PRINTER_TYPES:
        raise ValueError(f"printer type must be one of {', '.join(PRINTER_TYPES)}, not {printer_type!r}")


def list_printers(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM printers ORDER BY name").fetchall()


def get_printer(conn: sqlite3.Connection, printer_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM printers WHERE id = ?", (printer_id,)).fetchone()


def moonraker_key_left_out(printer: sqlite3.Row) -> bool:
    """Whether the printer had a key that a copy of the database left
    out: blank, where a printer that needs none has NULL. A copy writes
    it empty (connection.backup_to), Export as spaces
    (key_free_pages.py)."""
    key = printer["moonraker_key"]
    return key is not None and not key.strip()


def keep_moonraker_keys(copy: sqlite3.Connection, live: Iterable[sqlite3.Row]) -> None:
    """A copy about to take the place of the database whose printers are
    `live`: each of its printers that the live database still has keeps the
    live one's key, also when the copy is from before the keys were left
    out. The same printer is the one at the same address, or, when the
    address has changed since, of the same name. In the caller's
    transaction."""
    live = [p for p in live if p["moonraker_url"] and not moonraker_key_left_out(p)]
    by_address = {p["moonraker_url"]: p["moonraker_key"] for p in live}
    by_name = {p["name"]: p["moonraker_key"] for p in live}
    for printer_id, name, url in copy.execute(
        "SELECT id, name, moonraker_url FROM printers WHERE moonraker_url IS NOT NULL"
    ).fetchall():
        if url in by_address or name in by_name:
            key = by_address[url] if url in by_address else by_name[name]
            copy.execute("UPDATE printers SET moonraker_key = ? WHERE id = ?", (key, printer_id))


#: The three volume columns, by the axis the WebUI names them with.
_PRINTER_VOLUME_COLUMNS = {"x": "volume_x_mm", "y": "volume_y_mm", "z": "volume_z_mm"}


def set_printer_name(conn: sqlite3.Connection, printer_id: int, name: str) -> None:
    """Raises sqlite3.IntegrityError when another printer has that name
    - `printers.name` is UNIQUE, and the route turns it into a sentence.
    Its prints that were assigned to another printer say the new name too:
    they keep it once this one is deleted."""
    with conn:
        conn.execute("UPDATE printers SET name = ? WHERE id = ?", (name, printer_id))
        conn.execute("UPDATE print_runs SET printed_on = ? WHERE printed_on_id = ?", (name, printer_id))


def set_printer_type(conn: sqlite3.Connection, printer_id: int, printer_type: str) -> None:
    _known_type(printer_type)
    with conn:
        conn.execute("UPDATE printers SET printer_type = ? WHERE id = ?", (printer_type, printer_id))


def set_printer_volume(conn: sqlite3.Connection, printer_id: int, axis: str, mm: float | None) -> None:
    """One axis of the build volume. `axis` is "x", "y" or "z"; anything
    else is a programming error, not a user's, so it raises."""
    column = _PRINTER_VOLUME_COLUMNS[axis]
    with conn:
        conn.execute(f"UPDATE printers SET {column} = ? WHERE id = ?", (mm, printer_id))


#: What a person writes about a printer, a text each, by the name the
#: WebUI gives its box. Every one but the rack may be empty.
PRINTER_TEXTS = ("area", "rack", "brand", "model", "purpose")


def set_printer_text(conn: sqlite3.Connection, printer_id: int, column: str, text: str | None) -> None:
    """One of PRINTER_TEXTS. Any other name is a programming error."""
    if column not in PRINTER_TEXTS:
        raise ValueError(f"{column!r} is not one of a printer's texts")
    if column == "rack" and not text:
        raise ValueError("a printer is always in a rack")
    with conn:
        conn.execute(f"UPDATE printers SET {column} = ? WHERE id = ?", (text or None, printer_id))


def change_printers(
    conn: sqlite3.Connection, printer_ids: Collection[int], texts: Mapping[str, str], *, monitoring: bool | None = None
) -> None:
    """The same `texts` (of PRINTER_TEXTS, none empty) and *Live status*
    on several printers in use at once, all of it or, if the server dies
    meanwhile, none. Names and addresses are one printer's own, and are
    not here."""
    for column, text in texts.items():
        if column not in PRINTER_TEXTS:
            raise ValueError(f"{column!r} is not one of a printer's texts")
        if not text:
            raise ValueError(f"nothing to write as the {column} of several printers")
    said = [(f"{column} = ?", text) for column, text in texts.items()]
    if monitoring is not None:
        said.append(("monitoring_enabled = ?", int(monitoring)))
    if not said:
        return
    sets = ", ".join(column for column, _ in said)
    with conn:
        conn.executemany(
            f"UPDATE printers SET {sets} WHERE id = ? AND status = '{IN_USE}'",
            [(*(value for _, value in said), printer_id) for printer_id in printer_ids],
        )


def retire_printers(conn: sqlite3.Connection, printer_ids: Collection[int]) -> None:
    """Several at once, all or none."""
    with conn:
        conn.executemany(
            "UPDATE printers SET status = ? WHERE id = ?", [(RETIRED, printer_id) for printer_id in printer_ids]
        )


def printer_texts_used(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """What each of PRINTER_TEXTS already says on some printer, for its box
    to suggest."""
    return {
        column: [
            row[0]
            for row in conn.execute(
                f"SELECT {column} FROM printers WHERE {column} IS NOT NULL "
                f"GROUP BY {column} COLLATE NOCASE ORDER BY {column} COLLATE NOCASE"
            )
        ]
        for column in PRINTER_TEXTS
    }


def printers_by_type(conn: sqlite3.Connection) -> dict[str, int]:
    """How many printers, in use or retired, have each technology."""
    return dict(conn.execute("SELECT printer_type, COUNT(*) FROM printers GROUP BY printer_type").fetchall())


def remove_printer(conn: sqlite3.Connection, printer_id: int) -> int:
    """Delete a printer that has no recorded print. Returns how many it
    has; 0 means it is gone, anything else that it was left as it is.

    The prints are the record of what it did, and they go first, or to
    another printer, before it can. The count and the DELETE are one
    transaction, and `print_runs.printer_id` is RESTRICT, so the
    database refuses even a caller that forgets to ask."""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        runs = conn.execute("SELECT COUNT(*) FROM print_runs WHERE printer_id = ?", (printer_id,)).fetchone()[0]
        if not runs:
            conn.execute("DELETE FROM printers WHERE id = ?", (printer_id,))
    return runs


def models_printed_on(conn: sqlite3.Connection, printer_id: int, limit: int) -> tuple[int, list[sqlite3.Row]]:
    """How many models name this printer, and the first `limit` of them
    with their packs: what loses the printer's name when it is deleted."""
    total = conn.execute("SELECT COUNT(*) FROM models WHERE printer_id = ?", (printer_id,)).fetchone()[0]
    rows = conn.execute(
        """
        SELECT m.relative_path, p.id AS pack_id, p.display_name AS pack_name
        FROM models m JOIN packs p ON p.id = m.pack_id
        WHERE m.printer_id = ?
        ORDER BY p.display_name COLLATE NOCASE, m.relative_path
        LIMIT ?
        """,
        (printer_id, limit),
    ).fetchall()
    return total, rows


def set_printer_status(conn: sqlite3.Connection, printer_id: int, status: str) -> None:
    if status not in PRINTER_STATUSES:
        raise ValueError(f"printer status must be one of {', '.join(PRINTER_STATUSES)}, not {status!r}")
    with conn:
        conn.execute("UPDATE printers SET status = ? WHERE id = ?", (status, printer_id))


def set_printer_moonraker(
    conn: sqlite3.Connection,
    printer_id: int,
    *,
    url: str | None,
    api_key: str | None = None,
    monitoring_enabled: bool = True,
) -> None:
    """Point a printer at its Moonraker, or at nothing (`url=None`).

    Writes these three columns and no others, which is now how every
    printer column is written: one field, one writer, so no two
    concurrent edits can undo each other. Clearing the URL also clears
    `last_seen_at`, which described a machine this row no longer names.
    """
    with conn:
        conn.execute(
            """
            UPDATE printers
            SET moonraker_url = ?, moonraker_key = ?, monitoring_enabled = ?,
                last_seen_at = CASE WHEN ? IS NULL THEN NULL ELSE last_seen_at END
            WHERE id = ?
            """,
            (url, api_key if url else None, int(monitoring_enabled), url, printer_id),
        )


def set_printer_moonraker_url(conn: sqlite3.Connection, printer_id: int, url: str | None) -> None:
    """The address alone - the WebUI saves each printer field by itself.

    A changed address forgets `last_seen_at`, which described the machine
    at the old one; an unchanged one keeps it, so saving the same value
    again does not make a printer look as if it had never answered.
    Clearing it also forgets the key, as set_printer_moonraker does."""
    with conn:
        conn.execute(
            """
            UPDATE printers
            SET last_seen_at = CASE WHEN moonraker_url IS ? THEN last_seen_at END,
                moonraker_key = CASE WHEN ? IS NULL THEN NULL ELSE moonraker_key END,
                moonraker_url = ?
            WHERE id = ?
            """,
            (url, url, url, printer_id),
        )


def set_printer_moonraker_key(conn: sqlite3.Connection, printer_id: int, api_key: str | None) -> None:
    with conn:
        conn.execute("UPDATE printers SET moonraker_key = ? WHERE id = ?", (api_key, printer_id))


def set_printer_monitoring(conn: sqlite3.Connection, printer_id: int, enabled: bool) -> None:
    with conn:
        conn.execute("UPDATE printers SET monitoring_enabled = ? WHERE id = ?", (int(enabled), printer_id))


def mark_printer_seen(conn: sqlite3.Connection, printer_id: int) -> None:
    with conn:
        conn.execute("UPDATE printers SET last_seen_at = ? WHERE id = ?", (_now_iso(), printer_id))


def list_importable_printers(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Printers the history import should ask: in use, and reachable at
    some configured address. A retired printer keeps its prints but is
    never contacted."""
    return conn.execute(
        "SELECT * FROM printers WHERE status = 'in_use' AND moonraker_url IS NOT NULL ORDER BY name"
    ).fetchall()
