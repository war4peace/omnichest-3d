"""What a model's file was found to be when it was read (schema 58):
rendering/integrity.py's verdict, kept in the main database beside the
model - a verdict is not regenerable without reading the file again, as a
thumbnail is.

A row is a verdict: `kind` one of 'damaged', 'cut_short', 'empty' or
'no_model', and NULL for a file found sound. No row is a file not judged:
one refused before it was read (over the render limit, unreachable), a
format the rule does not judge, or one drawn before the judgement existed.
A model the check job passed over unjudged is kept apart, with the reading
it was found under (`model_checks_passed`, schema 61).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence

from omnichest3d.library_db.common import _now_iso

#: A verdict as rendering/integrity.Verdict holds it: (kind or None,
#: detail). library_db takes the plain pair and imports no renderer.
Check = tuple[str | None, str]


def record_check(conn: sqlite3.Connection, model_id: int, check: Check | None) -> None:
    """Writes a model's verdict, in the caller's transaction - the one
    that records its thumbnail or its failure, so the two never disagree
    about which reading of the file they describe. A verdict replaces the
    one before. `None` writes nothing: a render that did not judge the
    file says nothing about it, and leaves a verdict already made. Not
    for a model deleted while it rendered."""
    if check is None:
        return
    kind, detail = check
    conn.execute(
        """
        INSERT OR REPLACE INTO model_checks (model_id, kind, detail, checked_at)
        SELECT ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM models WHERE id = ?)
        """,
        (model_id, kind, detail, _now_iso(), model_id),
    )


def model_check(conn: sqlite3.Connection, model_id: int) -> sqlite3.Row | None:
    """A model's verdict row, or None when it has not been judged."""
    return conn.execute(
        "SELECT kind, detail, checked_at FROM model_checks WHERE model_id = ?", (model_id,)
    ).fetchone()


def is_corrupted(conn: sqlite3.Connection, model_id: int) -> bool:
    """Whether the model's file was found corrupted - what its badge says,
    and why its Open... offers no slicer."""
    row = model_check(conn, model_id)
    return row is not None and row["kind"] is not None


def corrupted_among(conn: sqlite3.Connection, model_ids: Sequence[int]) -> set[int]:
    """The models among `model_ids` whose file was found corrupted: the
    ticked models' Open... refuses while one of them is. A selection is at
    most a few hundred ids, one variable each."""
    if not model_ids:
        return set()
    marks = ", ".join("?" * len(model_ids))
    rows = conn.execute(
        f"SELECT model_id FROM model_checks WHERE kind IS NOT NULL AND model_id IN ({marks})", tuple(model_ids)
    )
    return {row[0] for row in rows}


def not_corrupted_sql(model_id: str) -> str:
    """A condition: the model the column `model_id` names was not found
    corrupted. For the queries that borrow a model's picture for its pack
    - its card and list row, its page, the admin pages and Choose cover's
    renders - which take only a sound model's, since a corrupted one's
    picture is its sound part and shows it as sound.

    Given the thumbnail's `model_id`, so the verdict is sought, one seek
    of model_checks' primary key, only for a model found drawn: given the
    model's own id, SQLite sought one for every model it walked first,
    and the 24 largest packs' cards took 52 ms rather than 27 (a copy of
    live)."""
    return f"NOT EXISTS (SELECT 1 FROM model_checks sc WHERE sc.model_id = {model_id} AND sc.kind IS NOT NULL)"


#: The corrupted rows and their models, read from the rows towards the
#: models: schema 59's partial index first, then each model by its key,
#: so a reader costs the corrupted rows whatever the library holds. CROSS
#: JOIN is SQLite's way of fixing that order - with a plain JOIN and no
#: table statistics (live has none), the library's count went from its
#: packs to their 700,110 models and probed the index for each: 50 ms,
#: where this takes 0.1. Every reader below joins through it.
CORRUPTED_MODELS_SQL = (
    "model_checks c INDEXED BY idx_model_checks_corrupted CROSS JOIN models m ON m.id = c.model_id"
)

#: The packs holding a corrupted model, as a subquery for `p.id IN
#: (...)`, which SQLite evaluates once per statement.
CORRUPTED_PACKS_SQL = f"SELECT m.pack_id FROM {CORRUPTED_MODELS_SQL} WHERE c.kind IS NOT NULL"


def corrupted_models(conn: sqlite3.Connection, pack_id: int, limit: int = 100) -> tuple[int, list[sqlite3.Row]]:
    """A pack's corrupted models, (how many, the first `limit` of them in
    path order) - the pack page's Corrupted block."""
    joined = f"FROM {CORRUPTED_MODELS_SQL} WHERE c.kind IS NOT NULL AND m.pack_id = ?"
    total = conn.execute(f"SELECT COUNT(*) {joined}", (pack_id,)).fetchone()[0]
    if not total:
        return 0, []
    rows = conn.execute(
        f"SELECT m.id, m.relative_path, c.kind, c.detail {joined} ORDER BY m.relative_path, m.id LIMIT ?",
        (pack_id, limit),
    ).fetchall()
    return total, rows


def corrupted_counts(conn: sqlite3.Connection, folder_id: int) -> tuple[int, int]:
    """(corrupted files, packs holding them) in one library - the Libraries
    page's line, on its 3-second poll. The packs are what
    `library:"<label>" corrupted:yes` lists: a library's label names its
    one folder."""
    files, packs = conn.execute(
        f"SELECT COUNT(*), COUNT(DISTINCT m.pack_id) FROM {CORRUPTED_MODELS_SQL} "
        "CROSS JOIN packs p ON p.id = m.pack_id WHERE c.kind IS NOT NULL AND p.folder_id = ?",
        (folder_id,),
    ).fetchone()
    return files, packs


# --- the check job ------------------------------------------

#: The models a reading has drawn or attempted: every one with a
#: thumbnail, and every one with a failure but for a model refused for
#: its size, which was never read. From the thumbnails' index, which
#: holds the 229,069 drawn, rather than from the 700,110 models: the
#: library's count takes 68 ms this way and 280 from its models.
_DRAWN_SQL = """
    SELECT t.model_id AS id FROM images.thumbnails t INDEXED BY idx_thumbnails_present
    UNION ALL
    SELECT f.model_id FROM thumbnail_failures f WHERE f.reason <> 'too_large' AND NOT EXISTS (
        SELECT 1 FROM images.thumbnails t2 INDEXED BY idx_thumbnails_present WHERE t2.model_id = f.model_id
    )
"""


def _to_check(columns: str, exts: tuple[str, ...]) -> str:
    placeholders = ",".join("?" * len(exts))
    return f"""
        SELECT {columns} FROM ({_DRAWN_SQL}) d
        CROSS JOIN models m ON m.id = d.id
        CROSS JOIN packs p ON p.id = m.pack_id
        WHERE p.folder_id = ? AND p.missing_since IS NULL AND m.ext IN ({placeholders})
        AND NOT EXISTS (SELECT 1 FROM model_checks c WHERE c.model_id = m.id)
        AND NOT EXISTS (SELECT 1 FROM model_checks_passed s WHERE s.model_id = m.id AND s.reading_id = ?)
    """


def latest_reading_id(conn: sqlite3.Connection, folder_id: int) -> int:
    """The id of the library's latest reading - its last import - or 0
    for a library never read: what a model passed over is found under."""
    return conn.execute("SELECT MAX(id) FROM library_imports WHERE folder_id = ?", (folder_id,)).fetchone()[0] or 0


def count_models_to_check(conn: sqlite3.Connection, folder_id: int, exts: tuple[str, ...]) -> int:
    """How many of one library's models of the formats `exts` were drawn or
    attempted and never judged: drawn before files were checked, or whose
    reading could not judge them - the Libraries page's *N models were drawn
    before files were checked*. Not one the check passed over since the
    library was last read: a press would pass over it again, and the line
    would never go."""
    reading = latest_reading_id(conn, folder_id)
    return conn.execute(_to_check("COUNT(*)", exts), (folder_id, *exts, reading)).fetchone()[0]


def models_to_check(conn: sqlite3.Connection, folder_id: int, exts: tuple[str, ...]) -> list[sqlite3.Row]:
    """count_models_to_check's models, pack by pack, in path order - the
    order their folders lie in on the share."""
    reading = latest_reading_id(conn, folder_id)
    return conn.execute(
        _to_check("m.id, m.pack_id, m.relative_path, m.ext, m.size_bytes, p.stl_out_path", exts)
        + " ORDER BY p.stl_out_path, m.relative_path",
        (folder_id, *exts, reading),
    ).fetchall()


def judged_drawn_before(conn: sqlite3.Connection, folder_id: int, kinds: tuple[str, ...], since: str) -> list[int]:
    """One library's models already judged one of `kinds` whose thumbnail
    was drawn before `since` - judged by the 3D view on a first opening,
    which drew nothing. From the corrupted rows, through their index."""
    placeholders = ",".join("?" * len(kinds))
    return [
        row[0]
        for row in conn.execute(
            f"""
            SELECT m.id FROM {CORRUPTED_MODELS_SQL}
            CROSS JOIN packs p ON p.id = m.pack_id
            CROSS JOIN images.thumbnails t INDEXED BY idx_thumbnails_present ON t.model_id = m.id
            WHERE c.kind IN ({placeholders}) AND p.folder_id = ? AND t.generated_at < ?
            ORDER BY m.id
            """,
            (*kinds, folder_id, since),
        )
    ]


def record_reading(conn: sqlite3.Connection, model_id: int, size_bytes: int, check: Check) -> bool:
    """The check job's verdict on a model, in the caller's transaction -
    written only while the model is the file it read, `size_bytes` long:
    one a reading has since found changed has had its pictures and its
    verdict let go, and is judged again when it is drawn. Whether it was
    written."""
    kind, detail = check
    return (
        conn.execute(
            """
            INSERT OR REPLACE INTO model_checks (model_id, kind, detail, checked_at)
            SELECT ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM models WHERE id = ? AND size_bytes = ?)
            """,
            (model_id, kind, detail, _now_iso(), model_id, size_bytes),
        ).rowcount
        > 0
    )


#: Why the check job passed over a model without judging it (schema 61).
PASSED_REASONS = ("changed", "gone", "too_large", "unreadable", "refused")


def record_passed_over(conn: sqlite3.Connection, model_id: int, size_bytes: int, reason: str, reading_id: int) -> bool:
    """The check job passed over a model, `size_bytes` long as it was
    listed, unjudged for `reason`, under the library's reading
    `reading_id` - in the caller's transaction, and only while the model
    is still that long: one a reading has since found changed is judged
    when it is drawn. Whether it was written."""
    assert reason in PASSED_REASONS, reason
    return (
        conn.execute(
            """
            INSERT OR REPLACE INTO model_checks_passed (model_id, reading_id, reason, passed_at)
            SELECT ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM models WHERE id = ? AND size_bytes = ?)
            """,
            (model_id, reading_id, reason, _now_iso(), model_id, size_bytes),
        ).rowcount
        > 0
    )


def thumbnail_drawn_before(conn: sqlite3.Connection, model_id: int, since: str) -> bool:
    """Whether the model's thumbnail was drawn before `since`."""
    row = conn.execute(
        "SELECT generated_at FROM images.thumbnails INDEXED BY idx_thumbnails_present WHERE model_id = ?",
        (model_id,),
    ).fetchone()
    return row is not None and row[0] < since
