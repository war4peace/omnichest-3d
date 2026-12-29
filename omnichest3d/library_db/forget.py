"""Forgetting a library: every row it holds taken out of the database - its
packs and everything that hangs off them, the bytes in the attached images
store, its imports - and nothing taken off its share.

The largest delete this tool makes, so it is made in short transactions
(architecture.md, "Forgetting a library"): one step is the next
packs whose models and index rows add up to a budget the caller sets, and
a pack bigger than the budget on its own goes a budget at a time. The
caller measures each step and sets the next budget from it
(execution/forget_library.py); nothing here guesses a size.

And forgetting the packs gone from a library's share: the same steps over a
list of packs (forget_next_of), and what a reading found gone (gone_packs).
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from omnichest3d.library_db.common import _chunked, keep_pack_size
from omnichest3d.library_db.images import _forget_model_images, _forget_pack_images
from omnichest3d.library_db.packs import _picked_packs

#: The most packs one step reads the weight of and deletes. A pack weighs
#: at least one row, so a budget of thousands would otherwise read the
#: weights of thousands of packs to delete a few heavy ones.
MAX_PACKS_PER_STEP = 500


def forget_summary(conn: sqlite3.Connection, folder_id: int) -> sqlite3.Row:
    """What forgetting library `folder_id` takes out of the database, for
    the pop-up that shows it before anything goes: _what_goes's counts,
    and its imports."""
    return conn.execute(
        f"""
        SELECT {_what_goes(lambda p: f"{p}.folder_id = :folder")},
            (SELECT COUNT(*) FROM library_imports WHERE folder_id = :folder) AS import_count
        """,
        {"folder": folder_id},
    ).fetchone()


def gone_summary(conn: sqlite3.Connection, pack_ids: Sequence[int]) -> sqlite3.Row:
    """What forgetting the packs `pack_ids` takes out of the database: the
    gone packs' pop-up, the same counts as a library's."""
    with _picked_packs(conn, pack_ids):
        return conn.execute(f"SELECT {_what_goes(lambda p: f'{p}.id IN picked_packs')}").fetchone()


def _what_goes(packs: Callable[[str], str]) -> str:
    """The counts a forget's pop-up shows, over the packs `packs` picks out
    - a condition on the packs alias it is handed. Correlated subqueries,
    as pack_deletion_summary: counts over different tables would fan out
    against each other in one join. A person who marked a pack and three
    of its models is one account, and a print job with plates from
    several of its packs is one job.

    Each count reads an index alone: the models' through
    idx_models_pack_ext_size, the thumbnails' through idx_thumbnails_present
    - never a page of the thumbnails table, whose rows sit among their
    pictures' bytes."""
    marked = f"({packs('pp')} OR {packs('mp')})"
    marks = (
        "FROM user_marks u LEFT JOIN packs pp ON pp.id = u.pack_id "
        "LEFT JOIN models m ON m.id = u.model_id LEFT JOIN packs mp ON mp.id = m.pack_id"
    )
    return f"""
            (SELECT COUNT(*) FROM packs p WHERE {packs('p')}) AS pack_count,
            (SELECT COUNT(*) FROM models m JOIN packs p ON p.id = m.pack_id
              WHERE {packs('p')}) AS model_count,
            (SELECT COALESCE(SUM(m.size_bytes), 0) FROM models m JOIN packs p ON p.id = m.pack_id
              WHERE {packs('p')}) AS model_bytes,
            (SELECT COUNT(*) FROM pack_files f JOIN packs p ON p.id = f.pack_id
              WHERE {packs('p')}) AS file_count,
            (SELECT COUNT(*) FROM images.thumbnails t INDEXED BY idx_thumbnails_present
              JOIN models m ON m.id = t.model_id
              JOIN packs p ON p.id = m.pack_id WHERE {packs('p')}) AS thumbnail_count,
            (SELECT COUNT(*) FROM pack_covers c JOIN packs p ON p.id = c.pack_id
              WHERE {packs('p')} AND c.source = 'admin') AS chosen_cover_count,
            (SELECT COUNT(*) FROM pack_tags t JOIN packs p ON p.id = t.pack_id
              WHERE {packs('p')}) AS tag_link_count,
            (SELECT COUNT(DISTINCT t.tag_id) FROM pack_tags t JOIN packs p ON p.id = t.pack_id
              WHERE {packs('p')}) AS tag_count,
            (SELECT COUNT(*) {marks} WHERE u.kind = 'favorite' AND {marked}) AS favorite_count,
            (SELECT COUNT(DISTINCT u.user_id) {marks} WHERE u.kind = 'favorite' AND {marked}) AS favorited_by,
            (SELECT COUNT(*) {marks} WHERE u.kind = 'wishlist' AND {marked}) AS wishlist_count,
            (SELECT COUNT(DISTINCT u.user_id) {marks} WHERE u.kind = 'wishlist' AND {marked}) AS wishlisted_by,
            (SELECT COUNT(DISTINCT o.print_job_id) FROM print_job_objects o
              LEFT JOIN packs pp ON pp.id = o.pack_id
              LEFT JOIN models m ON m.id = o.model_id LEFT JOIN packs mp ON mp.id = m.pack_id
              WHERE {marked}) AS print_jobs,
            (SELECT COUNT(DISTINCT p.category) FROM packs p WHERE {packs('p')}) AS category_count"""


def largest_categories(conn: sqlite3.Connection, folder_id: int, limit: int = 8) -> list[sqlite3.Row]:
    """The library's first categories by packs, each with its models: the
    names that tell an admin which share this is, in the pop-up."""
    return conn.execute(
        """
        SELECT p.category, COUNT(*) AS pack_count,
               COALESCE(SUM((SELECT COUNT(*) FROM models m WHERE m.pack_id = p.id)), 0) AS model_count
        FROM packs p
        WHERE p.folder_id = ?
        GROUP BY p.category
        ORDER BY pack_count DESC, model_count DESC, p.category COLLATE NOCASE
        LIMIT ?
        """,
        (folder_id, limit),
    ).fetchall()


@dataclass(frozen=True)
class ForgetStep:
    """What one transaction of a forget took out."""

    #: Packs deleted whole - each with every row that hangs off it.
    packs: int
    #: Models and index rows deleted, the whole packs' among them: the
    #: step's weight, which the budget is counted in.
    models: int
    files: int
    #: How long the write transaction held the lock, its COMMIT included -
    #: and, unless the connection's wal_autocheckpoint is off, whatever
    #: checkpoint that COMMIT ran.
    seconds: float
    #: The packs deleted whole, by id.
    forgotten: tuple[int, ...] = ()

    @property
    def rows(self) -> int:
        return self.models + self.files


def forget_next_packs(conn: sqlite3.Connection, folder_id: int, budget: int) -> ForgetStep | None:
    """One short transaction of forgetting library `folder_id`: its next
    packs, whole, while their models and index rows stay within `budget`
    - or, when the next pack alone holds more, `budget` of its own models
    and index rows, the pack left for a later step. None when the library
    holds no packs.

    Each pack goes the way Delete Pack's does (delete_pack): the bytes
    across the ATTACH first, which ON DELETE CASCADE cannot reach, then
    the row, whose cascades take its models, index rows, tags, marks,
    cover and missing-file notes, and whose SET NULL unlinks its print
    jobs (print_job_objects_unlinked). count_orphaned_images stays 0."""
    weights = conn.execute(
        f"SELECT {_WEIGHT} FROM packs p WHERE p.folder_id = ? ORDER BY p.id LIMIT ?",
        (folder_id, max(1, min(budget, MAX_PACKS_PER_STEP))),
    ).fetchall()
    return _forget_by_weight(conn, weights, budget)


def forget_next_of(conn: sqlite3.Connection, pack_ids: Sequence[int], budget: int) -> ForgetStep | None:
    """forget_next_packs over the packs `pack_ids` rather than a library's:
    the packs gone from the share an admin confirmed. The caller hands back
    the ids left, less the step's `forgotten`; an id no pack has any more
    is passed over, and None is when none of them has one."""
    with _picked_packs(conn, pack_ids):
        weights = conn.execute(
            f"SELECT {_WEIGHT} FROM packs p WHERE p.id IN picked_packs ORDER BY p.id LIMIT ?",
            (max(1, min(budget, MAX_PACKS_PER_STEP)),),
        ).fetchall()
    return _forget_by_weight(conn, weights, budget)


#: A pack's weight in a forget's budget: its models and index rows.
_WEIGHT = (
    "p.id, (SELECT COUNT(*) FROM models m WHERE m.pack_id = p.id) AS models, "
    "(SELECT COUNT(*) FROM pack_files f WHERE f.pack_id = p.id) AS files"
)


def _forget_by_weight(conn: sqlite3.Connection, weights: list[sqlite3.Row], budget: int) -> ForgetStep | None:
    """The step forget_next_packs and forget_next_of take, over the packs
    `weights` names in the order it names them."""
    if not weights:
        return None
    first = weights[0]
    if first["models"] + first["files"] > budget:
        return _forget_part_of_pack(conn, first["id"], budget)
    chosen, models, files = [], 0, 0
    for row in weights:
        if chosen and models + files + row["models"] + row["files"] > budget:
            break
        chosen.append(row["id"])
        models += row["models"]
        files += row["files"]
    started = time.monotonic()
    with conn:
        for chunk in _chunked(chosen):
            _forget_pack_images(conn, chunk)
            conn.execute(f"DELETE FROM packs WHERE id IN ({','.join('?' * len(chunk))})", tuple(chunk))
    return ForgetStep(
        packs=len(chosen), models=models, files=files, seconds=time.monotonic() - started, forgotten=tuple(chosen)
    )


def _forget_part_of_pack(conn: sqlite3.Connection, pack_id: int, budget: int) -> ForgetStep:
    """`budget` of one big pack's models and index rows - its models
    first, with their thumbnails - so no transaction holds the lock for a
    whole pack of a hundred thousand files. The pack row and what is left
    of it go in a later step."""
    model_ids = [
        row[0]
        for row in conn.execute(
            "SELECT id FROM models WHERE pack_id = ? ORDER BY id LIMIT ?", (pack_id, budget)
        )
    ]
    started = time.monotonic()
    with conn:
        for chunk in _chunked(model_ids):
            _forget_model_images(conn, chunk)
            conn.execute(f"DELETE FROM models WHERE id IN ({','.join('?' * len(chunk))})", tuple(chunk))
        files = 0
        if budget > len(model_ids):
            files = conn.execute(
                "DELETE FROM pack_files WHERE rowid IN "
                "(SELECT rowid FROM pack_files WHERE pack_id = ? LIMIT ?)",
                (pack_id, budget - len(model_ids)),
            ).rowcount
            keep_pack_size(conn, pack_id)
    return ForgetStep(packs=0, models=len(model_ids), files=files, seconds=time.monotonic() - started)


def gone_packs(
    conn: sqlite3.Connection,
    folder_id: int,
    *,
    category: str | None = None,
) -> list[sqlite3.Row]:
    """The packs of library `folder_id` a reading found gone from the share
    (packs.missing_since), by category and name, each with what is
    attached to it: its models and their size, thumbnails, marks, tags,
    a cover chosen by hand, and the print jobs that would lose their link.
    Only `category`'s, when it is named ('' for a pack with none).

    Nothing here looks at the share: whether each folder is still absent
    is execution/gone_packs.py's question."""
    conditions = ["p.folder_id = ?", "p.missing_since IS NOT NULL"]
    params: list[object] = [folder_id]
    if category is not None:
        conditions.append("COALESCE(p.category, '') = ?")
        params.append(category)
    marks = (
        "FROM user_marks u LEFT JOIN models um ON um.id = u.model_id "
        "WHERE u.kind = '{kind}' AND (u.pack_id = p.id OR um.pack_id = p.id)"
    )
    return conn.execute(
        f"""
        SELECT p.id, p.display_name, p.category, p.stl_out_path, p.folder_id, p.missing_since,
            (SELECT COUNT(*) FROM models m WHERE m.pack_id = p.id) AS model_count,
            (SELECT COALESCE(SUM(m.size_bytes), 0) FROM models m WHERE m.pack_id = p.id) AS model_bytes,
            (SELECT COUNT(*) FROM images.thumbnails t JOIN models m ON m.id = t.model_id
              WHERE m.pack_id = p.id) AS thumbnail_count,
            (SELECT COUNT(*) {marks.format(kind='favorite')}) AS favorite_count,
            (SELECT COUNT(*) {marks.format(kind='wishlist')}) AS wishlist_count,
            (SELECT COUNT(*) FROM pack_tags t WHERE t.pack_id = p.id) AS tag_count,
            EXISTS (SELECT 1 FROM pack_covers c WHERE c.pack_id = p.id AND c.source = 'admin') AS chosen_cover,
            (SELECT COUNT(DISTINCT o.print_job_id) FROM print_job_objects o
              LEFT JOIN models om ON om.id = o.model_id
              WHERE o.pack_id = p.id OR om.pack_id = p.id) AS print_jobs
        FROM packs p
        WHERE {' AND '.join(conditions)}
        ORDER BY p.category COLLATE NOCASE, p.display_name COLLATE NOCASE, p.id
        """,
        params,
    ).fetchall()


def gone_pack_count(conn: sqlite3.Connection, folder_id: int) -> int:
    """How many packs of library `folder_id` a reading found gone: the
    Libraries page's line, asked on every poll, so its partial index
    (idx_packs_missing) answers it and nothing looks at the share."""
    return conn.execute(
        "SELECT COUNT(*) FROM packs WHERE folder_id = ? AND missing_since IS NOT NULL", (folder_id,)
    ).fetchone()[0]


def pack_paths(conn: sqlite3.Connection) -> set[str]:
    """Every pack's folder, as stored: what the gone list holds a library's
    folders against, for one no pack has."""
    return {row[0] for row in conn.execute("SELECT stl_out_path FROM packs")}
