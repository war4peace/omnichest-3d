"""What every store in this package shares: the logger, the clock, the
statement-size limit, and the one definition of "a viewer may see this
pack".

Deliberately a leaf. Nothing here imports another module of the package,
which is what keeps the imports between them pointing one way.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterable, Sequence
from datetime import datetime, timezone




logger = logging.getLogger(__name__)

#: The schema name the second file is ATTACHed under. Not `thumbnails`,
#: which is also a table name in it - `images.thumbnails` reads as the
#: qualified table it is, where `thumbnails.thumbnails` reads as a typo.
IMAGES_SCHEMA = "images"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _delete_units_not_in(conn: sqlite3.Connection, table: str, live_unit_ids: Iterable[str]) -> int:
    """Delete every row of `table` (keyed on unit_id) whose unit is not in
    `live_unit_ids`, and return how many went.

    A TEMP TABLE rather than `NOT IN (?, ?, ...)`: `stl_dl` holds
    thousands of units at target scale, and a parameter list that long is
    a query that works until the day the backlog is big. `table` is always
    a constant from this package, never user text."""
    with conn:
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS live_units (unit_id TEXT PRIMARY KEY)")
        conn.execute("DELETE FROM live_units")
        conn.executemany("INSERT OR IGNORE INTO live_units (unit_id) VALUES (?)", ((u,) for u in live_unit_ids))
        removed = conn.execute(
            f"DELETE FROM {table} WHERE unit_id NOT IN (SELECT unit_id FROM live_units)"
        ).rowcount
        conn.execute("DELETE FROM live_units")
    return removed


#: How many ids go into one statement. SQLite's compiled parameter
#: ceiling is 32,766 on 3.32+, so on the build this ships with it is NOT
#: reachable even by selecting the whole of a large library - which
#: means no test can prove the loop is needed by breaking without it. It
#: is here for the statement's shape rather than for a limit: a `WHERE
#: id IN (...)` built from eleven thousand parameters is a 24 KB string
#: SQLite has to parse. What IS guarded is the boundary behaviour, in
#: test_a_duplicate_id_is_counted_once_even_across_two_statements.
_MAX_PARAMETERS_PER_STATEMENT = 500


def _chunked(values: Sequence, size: int | None = None):
    # Read at CALL time, not bound as a default: a default argument is
    # evaluated once at import, so the constant above could never be
    # changed - which is how the boundary test came to pass against code
    # that was not chunking at all.
    size = size or _MAX_PARAMETERS_PER_STATEMENT
    for start in range(0, len(values), size):
        yield values[start : start + size]


#: Below this, a fragment is no use to the trigram index - three
#: characters is one trigram, and FTS5 has nothing to look up for two.
#: A term that yields no usable fragment falls back to the plain LIKE
#: scan it always did, which is slow and correct rather than fast and
#: wrong.
_FTS_MIN_FRAGMENT = 3


# The longest name a paired client computer may carry
# (webui/pairing.py cleans every name down to this).
CLIENT_COMPUTER_NAME_MAX = 64


def library_not_ready_sql(folder: str) -> str:
    """Whether the library `folder` - an SQL expression for its id - was
    added with one press and is not ready yet: its packs cannot be browsed
    with their covers (schema 96). A probe of a partial index holding only
    such imports."""
    return (
        f"EXISTS (SELECT 1 FROM library_imports nr WHERE nr.folder_id = {folder} "
        "AND nr.unattended = 1 AND nr.ready_at IS NULL)"
    )


def visible_to_viewers_sql(alias: str = "p") -> str:
    """The one definition of "a viewer may see this pack", as a SQL
    fragment over an aliased `packs` row.

    **Hiding is not one WHERE clause, and that is the trap.** The pack
    list is the obvious place; the pack page, the thumbnails, the covers,
    the previews, the three download routes, the wishlist and the facet
    counts are the ones that decide whether this is a feature or a
    decoration. A hidden pack reachable by typing its id is not hidden.
    Everything that serves pack content to a viewer composes this, so
    there is one rule to change rather than nine to keep in step.

    **A pack whose library is set aside, or was not there when last looked
    at, is hidden too**: its files cannot be served, and an admin sees it
    with a badge saying why. One primary-key probe per pack.

    **So is a pack in a library whose first reading waits for an admin's
    review**: until the admin says the path was right, a wrong one would show
    viewers someone else's folders. A probe of a partial index holding only
    the imports in review.

    **So is a pack in a library being added with one press, until it is
    ready**, also while the adding is paused or has failed
    (library_not_ready_sql).

    **So is a pack whose folder is gone from the share**: marked by a reading
    or by Read again (`missing_since`), it has no files to show or to
    download, and an admin sees it with a badge.
    """
    return (
        f"({alias}.hidden = 0 AND {alias}.missing_since IS NULL AND NOT EXISTS ("
        f"SELECT 1 FROM hidden_categories hc WHERE hc.name = {alias}.category) AND NOT EXISTS ("
        f"SELECT 1 FROM library_folders lf WHERE lf.id = {alias}.folder_id "
        "AND (lf.set_aside_at IS NOT NULL OR lf.unavailable_since IS NOT NULL)) AND NOT EXISTS ("
        f"SELECT 1 FROM library_imports li "
        f"WHERE li.folder_id = {alias}.folder_id AND li.status = 'review') "
        f"AND NOT {library_not_ready_sql(f'{alias}.folder_id')})"
    )


def thumbnails_wait_sql(folder: str = "f") -> str:
    """The one definition of "this library's thumbnails wait", as a SQL fragment
    over an aliased `library_folders` row: an admin holds them (schema 42), or
    its first reading waits for the admin's review (schema 44) - a wrong path's
    folders are never written a preview into - or it is set aside, no longer
    among the configured libraries: a share the admin took out, or one a
    restored copy knew and this server does not, is never read for drawing nor
    written a preview into, and is drawn again when it comes back - or it is
    being added with one press and is not ready (library_not_ready_sql): its
    thumbnails come after its covers. Every reader of what is left to render
    passes over such a library; test_thumbnail_hold.py finds the readers and
    fails on one that does not ask this."""
    return (
        f"({folder}.thumbnails_held_at IS NOT NULL OR {folder}.set_aside_at IS NOT NULL OR EXISTS ("
        f"SELECT 1 FROM library_imports li "
        f"WHERE li.folder_id = {folder}.id AND li.status = 'review') "
        f"OR {library_not_ready_sql(f'{folder}.id')})"
    )


def pack_size_sql(alias: str = "p") -> str:
    """The one definition of a pack's size on disk, as a SQL fragment
    over an aliased `packs` row: the bytes the content index holds for
    it, kept on the row as `packs.size_bytes` (schema 51).

    The content index, not the models: `pack_files` is every file the
    pack holds - images, instructions and project files as well as models
    - and leaves out only macOS metadata, symlinks and the tool's own
    `_img_` renders. On one library the models alone missed 12.5 GB of
    571 GB.

    **NULL means not known yet, never zero.** The size is set when a pass
    over the pack has FINISHED, with `files_indexed_at`, and a pass
    commits its rows as it goes, so a pack mid-pass has a sum that is a
    wrong number which looks right. An indexed pack with no files is a
    real 0.

    Kept, not summed where it is read, because the list orders by it:
    summed per pack, every page and every scrolled chunk of the Size sort
    added up all 1,035,034 rows of one library's index - 1.2 s against
    0.05 s for the other sorts. Every writer of `pack_files` re-sums the
    pack it changed, in its own transaction (keep_pack_size), and
    idx_packs_size serves the sort both ways round.

    One definition because three things read it - the list's column, its
    header and the sort chip - and a column that disagreed with the order
    it is drawn in is the failure normalize_sort exists to prevent for
    the sort key.
    """
    return f"{alias}.size_bytes"


#: What `packs.size_bytes` is set to, in an UPDATE of `packs`: the bytes
#: the content index holds for the row's pack, summed out of
#: idx_pack_files_pack_size alone - through the primary key the sum reads
#: every row of the table.
PACK_SIZE_FROM_INDEX_SQL = "(SELECT COALESCE(SUM(pf.size_bytes), 0) FROM pack_files pf WHERE pf.pack_id = packs.id)"


def keep_pack_size(conn: sqlite3.Connection, pack_id: int) -> None:
    """Re-sum one pack's size from its index rows (pack_size_sql), inside
    the caller's transaction. Every writer of `pack_files` calls it for
    the pack it changed - test_pack_size.py finds them and fails on one
    that does not. A pack no pass has finished keeps no size: the rows a
    pass has committed so far are not the pack."""
    conn.execute(
        f"UPDATE packs SET size_bytes = {PACK_SIZE_FROM_INDEX_SQL} WHERE id = ? AND files_indexed_at IS NOT NULL",
        (pack_id,),
    )
