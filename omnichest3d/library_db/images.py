"""The rendered bytes, and the rows that point at them: model
thumbnails, the failures that explain a missing one, and pack covers.

Every one of these lives in the ATTACHed `images` database, where `ON
DELETE CASCADE` cannot reach - which is why `_forget_model_images` and
the two beside it exist, and why every place that removes a row deletes
the bytes itself.
"""

from __future__ import annotations

import hashlib
import itertools
import sqlite3
import string
from collections.abc import Collection, Iterable, Sequence



from omnichest3d import previews_folder
from omnichest3d.library_db.checks import CORRUPTED_MODELS_SQL, Check, not_corrupted_sql, record_check
from omnichest3d.library_db.common import (
    _chunked,
    _now_iso,
    pack_size_sql,
    thumbnails_wait_sql,
    visible_to_viewers_sql,
)


def _forget_model_images(conn: sqlite3.Connection, model_ids: Sequence[int]) -> None:
    """What `ON DELETE CASCADE` used to do, for the rows that now live
    across an ATTACH where it cannot reach.

    Every site that removes a `models` row calls this in the SAME
    transaction. An orphan is not harmless: ids are reused, so a stray
    BLOB becomes the picture of whichever model next takes its id - as
    after a restore, where the orphans come from outside this function's
    reach and _reconcile_image_store sweeps them on open. Here it is
    simply never made.
    """
    if model_ids:
        conn.executemany(
            "DELETE FROM images.thumbnails WHERE model_id = ?", [(model_id,) for model_id in model_ids]
        )


def _forget_cover_images(conn: sqlite3.Connection, pack_ids: Sequence[int]) -> None:
    """A pack's rendered COVER bytes and nothing else.

    Split from the whole-pack version below because the difference is
    where a real bug lived for the length of one test run: choosing a
    different cover, clearing one, and the vendor-logo sweep all discard
    a cover - and none of them touches the pack's models. Calling the
    wider one there wiped every model thumbnail in the pack.
    """
    if pack_ids:
        placeholders = ",".join("?" * len(pack_ids))
        conn.execute(
            f"DELETE FROM images.pack_cover_images WHERE pack_id IN ({placeholders})", tuple(pack_ids)
        )


def _forget_pack_images(conn: sqlite3.Connection, pack_ids: Sequence[int]) -> None:
    """Everything a pack owns: its cover's bytes, and every one of its
    models' thumbnails. For the pack itself going away, and nothing
    smaller - see _forget_cover_images.

    The models are read back rather than assumed gone, so the order this
    is called in does not matter: before the pack row is deleted it finds
    them by join, after it finds none and there is nothing left to free.
    """
    if not pack_ids:
        return
    placeholders = ",".join("?" * len(pack_ids))
    conn.execute(
        f"DELETE FROM images.thumbnails WHERE model_id IN "
        f"(SELECT id FROM models WHERE pack_id IN ({placeholders}))",
        tuple(pack_ids),
    )
    _forget_cover_images(conn, pack_ids)


def count_orphaned_images(conn: sqlite3.Connection) -> int:
    """Rows in the attached store whose owner in `main` has gone.

    Zero is the invariant every destructive path has to keep, and the
    only way to state it once rather than re-deriving it in each test.
    """
    return (
        conn.execute(
            "SELECT COUNT(*) FROM images.thumbnails t "
            "WHERE t.model_id NOT IN (SELECT id FROM models)"
        ).fetchone()[0]
        + conn.execute(
            "SELECT COUNT(*) FROM images.pack_cover_images i "
            "WHERE i.pack_id NOT IN (SELECT pack_id FROM pack_covers)"
        ).fetchone()[0]
    )


#: Every write keyed by a model id is conditional on the model still being
#: there. The thumbnail backfill renders without the library lock, so
#: Delete Pack can remove a model while its render is in flight;
#: delete_pack has freed the pack's pictures by the time the render lands,
#: and `images.thumbnails` has no foreign key back across the ATTACH to
#: refuse it. A late row stayed - and ids are reused, so the next model
#: filed showed the deleted one's picture for good, skipped by the
#: backfill because it had one. The check is part of the INSERT, one
#: statement, so no delete can land between it and the write.
_WHILE_THE_MODEL_EXISTS = "WHERE EXISTS (SELECT 1 FROM main.models WHERE id = ?)"


def record_thumbnail(
    conn: sqlite3.Connection,
    model_id: int,
    data: bytes,
    *,
    preview_owed: bool = False,
    preview_written: bool = False,
    check: Check | None = None,
    draw_seconds: float | None = None,
    from_picture: bool = False,
    preview_by_name: bool = False,
) -> bool:
    """Also clears any recorded failure for this model, in the same
    transaction: a model that renders is not a model that failed, and a
    stale row would keep counting against the summary forever.

    `preview_owed` is whether the render had to leave out the full-size
    preview because its library was read-only (schema 41), and is stored
    either way: a model that owed one and has now been rendered into a
    writable library owes nothing. Its thumbnail is the one it already had -
    this is INSERT OR IGNORE - which is the same picture. `preview_written` is
    whether the render wrote the preview, which settles a stale one (schema
    50). `check` is what the render found the file to be (schema 58,
    checks.record_check), written in the same transaction. `from_picture`
    marks one shrunk from the model's large picture
    (execution/picture_thumbnails.py) rather than drawn, and `preview_by_name`
    says that picture was the one named by the model's whole name, which the
    row then says too (`models.preview_by_name`), with the thumbnail and only
    when it is written. `draw_seconds` is how long the worker took to read and
    draw it (schema 74), kept on the model's row.

    Returns whether a thumbnail was written: not when the model already
    has one, and not when it was deleted while it rendered."""
    generated_at = _now_iso()
    with conn:
        written = conn.execute(
            f"""
            INSERT OR IGNORE INTO images.thumbnails (model_id, thumbnail_data, generated_at, from_picture)
            SELECT ?, ?, ?, ? {_WHILE_THE_MODEL_EXISTS}
            """,
            (model_id, data, generated_at, int(from_picture), model_id),
        ).rowcount
        if written:
            _stamp_thumbnails_through(conn, generated_at)
            if preview_by_name:
                conn.execute("UPDATE models SET preview_by_name = 1 WHERE id = ?", (model_id,))
        conn.execute("DELETE FROM thumbnail_failures WHERE model_id = ?", (model_id,))
        _set_preview_owed(conn, model_id, preview_owed)
        _settle_stale_preview(conn, model_id, preview_written)
        record_check(conn, model_id, check)
        _record_draw_seconds(conn, model_id, draw_seconds)
    return written > 0


def _record_draw_seconds(conn: sqlite3.Connection, model_id: int, seconds: float | None) -> None:
    """The model's last drawing time (schema 74). None - nothing drawn,
    or a caller that did not time it - leaves what was recorded."""
    if seconds is not None:
        conn.execute("UPDATE models SET draw_seconds = ? WHERE id = ?", (round(seconds, 3), model_id))


def _stamp_thumbnails_through(conn: sqlite3.Connection, generated_at: str) -> None:
    """The newest thumbnail this library database has seen written, kept
    in its own `meta` beside the write. A plain copy of the file - `cp`,
    not `db backup` - carries the store_id of the thumbnails beside it,
    so the pairing cannot tell it was restored; this can: a thumbnail
    newer than the stamp was written after the copy, and
    schema._reconcile_image_store drops it on the next open. Only ever
    moved forward, so a clock set back does not undo it."""
    conn.execute(
        "INSERT INTO main.meta (key, value) VALUES ('thumbnails_through', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value WHERE excluded.value > value",
        (generated_at,),
    )


def _set_preview_owed(conn: sqlite3.Connection, model_id: int, owed: bool) -> None:
    """Written only when it changes, so the backfill's ordinary render
    costs no extra page write."""
    conn.execute(
        "UPDATE models SET preview_owed = ? WHERE id = ? AND preview_owed <> ?", (int(owed), model_id, int(owed))
    )


def _settle_stale_preview(conn: sqlite3.Connection, model_id: int, preview_written: bool) -> None:
    """A render that wrote the full-size preview has written over a stale
    one (schema 50). One that did not - owed to a read-only library,
    previews off, the folder refused - leaves the mark, so the render
    that does write it still writes over the old."""
    if preview_written:
        conn.execute("UPDATE models SET preview_stale = 0 WHERE id = ? AND preview_stale <> 0", (model_id,))


def replace_thumbnail(
    conn: sqlite3.Connection,
    model_id: int,
    data: bytes,
    *,
    preview_owed: bool = False,
    preview_written: bool = False,
    preview_stale: bool = False,
    draw_seconds: float | None = None,
) -> bool:
    """Overwrite an existing thumbnail BLOB - the admin orientation-save
    re-render.

    record_thumbnail is INSERT OR IGNORE, because the backfill only ever
    fills in what is MISSING and must never redo a model it already has;
    so re-rendering one deliberately means deleting the old row first.
    Both in one transaction, and the fresh generated_at is a new ETag, so
    a client that had the old picture cached is told its copy is stale.
    Clears any recorded failure too, and stores `preview_owed` and settles
    a stale preview, exactly as record_thumbnail does. `preview_stale` is
    whether the large picture on disk shows the model as it was, and is
    this tool's: the pass that writes the one owed then writes over it.
    Returns whether it wrote, which it does not for a deleted model."""
    generated_at = _now_iso()
    with conn:
        conn.execute("DELETE FROM images.thumbnails WHERE model_id = ?", (model_id,))
        written = conn.execute(
            f"""
            INSERT INTO images.thumbnails (model_id, thumbnail_data, generated_at)
            SELECT ?, ?, ? {_WHILE_THE_MODEL_EXISTS}
            """,
            (model_id, data, generated_at, model_id),
        ).rowcount
        if written:
            _stamp_thumbnails_through(conn, generated_at)
        conn.execute("DELETE FROM thumbnail_failures WHERE model_id = ?", (model_id,))
        _set_preview_owed(conn, model_id, preview_owed)
        _settle_stale_preview(conn, model_id, preview_written)
        if preview_stale:
            conn.execute("UPDATE models SET preview_stale = 1 WHERE id = ?", (model_id,))
        _record_draw_seconds(conn, model_id, draw_seconds)
    return written > 0


def record_thumbnail_failure(
    conn: sqlite3.Connection,
    model_id: int,
    reason: str,
    detail: str,
    *,
    check: Check | None = None,
    drawing: int | None = None,
    interrupted: bool = False,
) -> None:
    """Records WHY a model produced no thumbnail.

    And since schema 71 what it was a failure OF: the file's bytes, as
    the content index's SHA-256 of it, and `drawing`, the version of the
    drawing that failed (thumbnailing.DRAWING_VERSION). For as long as
    both are the same the failure stands, and the backfill does not ask
    for the model again (failure_stands_sql): the same bytes drawn the
    same way fail the same way, and a library's thousands of failures
    would each be read again on every pass. Not for good: a file can fail
    for a reason that looks permanent, as a degenerate mesh, and render
    perfectly after a change to the drawing. A change to the drawing
    raises DRAWING_VERSION, and every failure is tried once more.
    `drawing` None records a failure that never stands - one the file's
    bytes do not decide, as a share that refused to be read. The row is
    REPLACEd on every attempt, so it always describes the most recent
    one.

    Nothing is recorded for a model deleted while it rendered - whose
    foreign key used to make this raise, out of the backfill's loop.

    `check` is what the render found the file to be, drawn or not
    (schema 58, checks.record_check): a file holding no model fails and
    is judged all the same, in the same transaction.

    `interrupted`: the kernel killed the model's worker while it drew,
    which is counted as the server's own stops are: the row keeps the
    count mark_thumbnail_attempt left, this stop among them, so the
    second stands as the second of those does. Every other failure starts
    the count over.
    """
    stops = (
        "MAX(1, COALESCE((SELECT interruptions FROM main.thumbnail_failures WHERE model_id = ?), 0))"
        if interrupted
        else "0"
    )
    with conn:
        conn.execute(
            f"""
            INSERT OR REPLACE INTO thumbnail_failures
                (model_id, reason, detail, attempted_at, sha256, drawing, interruptions)
            SELECT ?, ?, ?, ?, {_FILE_SHA256}, ?, {stops} {_WHILE_THE_MODEL_EXISTS}
            """,
            (model_id, reason, detail, _now_iso(), model_id, drawing, *((model_id,) if interrupted else ()), model_id),
        )
        record_check(conn, model_id, check)


#: The content index's SHA-256 of a model's file, the model's id its one
#: parameter; NULL for a file the index does not hold.
_FILE_SHA256 = """(SELECT pf.sha256 FROM main.models fm
    JOIN main.pack_files pf ON pf.pack_id = fm.pack_id AND pf.relative_path = fm.relative_path
    WHERE fm.id = ?)"""

#: What a model being drawn says until its result replaces it: the
#: reason a server that stopped mid-draw leaves.
INTERRUPTED_DETAIL = "the server stopped while drawing it"

#: In mark_thumbnail_attempt's update: whether the row holds stops of the
#: bytes and the drawing now marked, which the new stop is counted with.
_STOPPED_BEFORE = "interruptions > 0 AND sha256 IS excluded.sha256 AND drawing IS excluded.drawing"


def mark_thumbnail_attempt(conn: sqlite3.Connection, model_id: int, *, drawing: int | None) -> None:
    """Before the backfill hands `model_id` to be drawn: a failure saying
    the server stopped while drawing it, which the result replaces, or
    the pass's end removes if it was stopped (unmark_thumbnail_attempts).
    So it stays only where the server stopped with no say - a model that
    ran a worker out of memory takes the whole server with it, and each
    restart resumes the pass on that model - and counts the times in
    `interruptions`. Once is any stop, a power cut as well, and the model
    is drawn again, alone (thumbnailing._fits_beside); twice of the same
    bytes and drawing, and it stands as any failure does
    (failure_stands_sql). A kill for memory is one of those stops
    (record_thumbnail_failure's `interrupted`). The count starts over
    when the file's bytes or the drawing are not the ones stopped before."""
    with conn:
        conn.execute(
            f"""
            INSERT INTO thumbnail_failures (model_id, reason, detail, attempted_at, sha256, drawing, interruptions)
            SELECT ?, 'render_error', ?, ?, {_FILE_SHA256}, ?, 1 {_WHILE_THE_MODEL_EXISTS}
            ON CONFLICT(model_id) DO UPDATE SET
                interruptions = CASE WHEN {_STOPPED_BEFORE} THEN interruptions + 1 ELSE 1 END,
                detail = CASE WHEN {_STOPPED_BEFORE}
                    THEN ? || ' (' || (interruptions + 1) || ' times)' ELSE ? END || ', unless it is being drawn now',
                reason = excluded.reason, attempted_at = excluded.attempted_at,
                sha256 = excluded.sha256, drawing = excluded.drawing
            """,
            (
                model_id,
                f"{INTERRUPTED_DETAIL}, unless it is being drawn now",
                _now_iso(),
                model_id,
                drawing,
                model_id,
                INTERRUPTED_DETAIL,
                INTERRUPTED_DETAIL,
            ),
        )


def unmark_thumbnail_attempts(conn: sqlite3.Connection, model_ids: Iterable[int]) -> None:
    """The marks of models a pass handed out and did not record - stopped
    by a Pause, a Stop or a Restart, or not where the list said - which
    are drawn again in the next pass as if never begun."""
    with conn:
        conn.executemany(
            "DELETE FROM thumbnail_failures WHERE model_id = ? AND interruptions > 0", [(i,) for i in model_ids]
        )


def failure_stands_sql(drawing: int | None, model: str = "m") -> str:
    """The one definition of "this model's failure stands", as a SQL
    fragment over an aliased `models` row: its file is byte for byte the
    one that failed, by the content index's SHA-256, and `drawing` is the
    drawing that failed it. Not a refusal for size, which the render
    limit decides each pass without reading the file, nor a model the
    server stopped in only once (mark_thumbnail_attempt). `drawing` None:
    nothing stands, as before schema 71. Every reader of what is left to
    render asks it."""
    if drawing is None:
        return "0"
    return f"""EXISTS (SELECT 1 FROM main.thumbnail_failures tf
        JOIN main.pack_files tpf ON tpf.pack_id = {model}.pack_id AND tpf.relative_path = {model}.relative_path
        WHERE tf.model_id = {model}.id AND tf.drawing = {int(drawing)} AND tf.sha256 = tpf.sha256
          AND tf.reason <> 'too_large' AND (tf.interruptions = 0 OR tf.interruptions >= 2))"""


def _failures_in(since: str | None, until: str | None, folder_id: int | None) -> tuple[str, list]:
    """The WHERE clauses that narrow `thumbnail_failures f` (joined to
    `models m`) to what a link to the page counted, and their
    parameters.

    `since` and `until` are one backfill's start and finish, in the
    format `attempted_at` is written in (UTC, `datetime.isoformat`), so
    they compare as text: every failure a backfill records is stamped
    between the two, and a row tried again since carries the later
    attempt's stamp - the backfill's own failures, less those. Both
    ends are inclusive. `folder_id` is one library's."""
    clauses, params = [], []
    if since is not None:
        clauses.append("f.attempted_at >= ?")
        params.append(since)
    if until is not None:
        clauses.append("f.attempted_at <= ?")
        params.append(until)
    if folder_id is not None:
        clauses.append("m.pack_id IN (SELECT id FROM packs WHERE folder_id = ?)")
        params.append(folder_id)
    return "".join(f" AND {clause}" for clause in clauses), params


def count_thumbnail_failures_by_detail(
    conn: sqlite3.Connection,
    *,
    since: str | None = None,
    until: str | None = None,
    folder_id: int | None = None,
) -> list[sqlite3.Row]:
    """(reason, detail, n), commonest first - the library-wide version
    of the backfill summary's own breakdown, or one backfill's or one
    library's (`_failures_in`).

    Grouped on `detail` and not only on `reason`: "328 not a model"
    names a reason, and an admin needs the SUBJECT, such as 325 PNG
    images and 3 Photoshop documents wearing a .stl extension. The
    detail column holds exactly that.

    Unbounded details (an exception's message, a size) group to
    themselves, which is correct here in a way it is not in the run
    summary: this page is a list, and one row per distinct failure is
    what a list is for.
    """
    scope, params = _failures_in(since, until, folder_id)
    # The join only when a library narrows it: the whole list is the one
    # every library's count reads, and it needs no model to count a row.
    models = "JOIN models m ON m.id = f.model_id" if folder_id is not None else ""
    return conn.execute(
        f"""
        SELECT f.reason, f.detail, COUNT(*) AS n
        FROM thumbnail_failures f {models}
        WHERE 1 = 1{scope}
        GROUP BY f.reason, f.detail
        ORDER BY n DESC, f.reason, f.detail
        """,
        params,
    ).fetchall()


def list_thumbnail_failures(
    conn: sqlite3.Connection,
    *,
    reason: str,
    detail: str | None,
    limit: int,
    offset: int = 0,
    since: str | None = None,
    until: str | None = None,
    folder_id: int | None = None,
) -> list[sqlite3.Row]:
    """The models behind one (reason, detail) group, with enough of the
    pack to link to it - of the whole list, or of one backfill's or one
    library's (`_failures_in`). `detail` None is every model recorded
    for the reason, each with its own detail: a heading's Detailed list,
    in the order of what the file is and then the pack, its case aside,
    as the page writes each with a capital.

    Ordered by pack then path rather than by attempt time: 325 of one
    library's 339 are in one pack, and a reader scanning them wants them
    together.
    """
    scope, params = _failures_in(since, until, folder_id)
    if detail is None:
        which, order, given = "", "f.detail COLLATE NOCASE, f.detail, ", ()
    else:
        which, order, given = " AND f.detail = ?", "", (detail,)
    return conn.execute(
        f"""
        SELECT m.id, m.relative_path, m.size_bytes, p.id AS pack_id, p.display_name, p.category, f.detail
        FROM thumbnail_failures f
        JOIN models m ON m.id = f.model_id
        JOIN packs p ON p.id = m.pack_id
        WHERE f.reason = ?{which}{scope}
        ORDER BY {order}p.display_name, m.relative_path
        LIMIT ? OFFSET ?
        """,
        (reason, *given, *params, limit, offset),
    ).fetchall()


def list_models_missing_thumbnails(
    conn: sqlite3.Connection, exts: tuple[str, ...], folder_id: int | None = None, *, drawing: int | None = None
) -> list[sqlite3.Row]:
    """Used by execution/thumbnailing.py's generate_missing_thumbnails -
    a fully library-wide, run-agnostic background backfill (architecture.md,
    "The drawing pass"). `exts` is the caller's set of renderable
    extensions (thumbnailing.py's _RENDERERS.keys()), passed in rather
    than hardcoded here so this module stays decoupled from rendering
    specifics - and so every row returned is genuinely renderable (no
    repeated wasted work on formats that can never get a thumbnail).

    **In the order people look for them** (_DRAWING_ORDER): library by library,
    then by pack name, then by path, as a pack's page lists its models. A pass
    paused halfway leaves whole packs drawn, not thumbnails dotted across the
    library.

    `size_bytes` comes back because the backfill weighs each model by it: one
    starts only beside models that leave it the memory it needs, and one larger
    than the machine can hold is refused rather than attempted.

    `INDEXED BY` because SQLite, left to itself, answers "does this model have
    a thumbnail" with a rowid probe into `thumbnails` - whose leaves hold the
    image bytes, so asking it of every model reads most of a multi-gigabyte
    file. idx_thumbnails_present answers it alone: the count below went from
    552 ms to 200 ms at the target library. The index is created with the
    table, on every start (_IMAGES_SCHEMA_SQL), so it exists wherever the table
    does.

    A library whose thumbnails wait is passed over
    (library_db.thumbnails_wait_sql): an admin holds them, or its first reading
    waits for review. So does every reader of what is left to render: this,
    list_models_owing_previews and count_models_missing_thumbnails. And here,
    not in the count, a library that was not there when last looked at: its
    models are owed, and none of them can be drawn now.

    `folder_id`: one library's models only - the backfill renders one library
    at a time.

    Nor a model whose failure stands (failure_stands_sql): its file unchanged
    since `drawing` failed it.

    Nor a model of a pack whose folder is gone: it keeps its models, so that it
    comes back with them, and none of them can be read now. So say all five
    lists of what is owed."""
    placeholders = ",".join("?" * len(exts))
    one_library = "" if folder_id is None else "AND p.folder_id = ?"
    return conn.execute(
        f"""
        SELECT {_TO_RENDER}
        FROM models m
        JOIN packs p ON p.id = m.pack_id
        LEFT JOIN library_folders f ON f.id = p.folder_id
        LEFT JOIN thumbnails t INDEXED BY idx_thumbnails_present ON t.model_id = m.id
        WHERE t.model_id IS NULL AND m.ext IN ({placeholders}) AND NOT {thumbnails_wait_sql("f")} {one_library}
          AND f.unavailable_since IS NULL AND p.missing_since IS NULL AND NOT {failure_stands_sql(drawing)}
        ORDER BY {_DRAWING_ORDER}
        """,
        (*exts, *(() if folder_id is None else (folder_id,))),
    ).fetchall()


#: What the backfill needs of a model it renders: list_models_missing_
#: thumbnails' columns and list_models_owing_previews', one list. The
#: library's `read_only` is what state() last found, which the backfill asks
#: again before each round. `preview_stale` says the preview on disk shows a
#: file that has since changed, and is to be written over. `preview_by_name`
#: names the preview `_img_/<name>.<ext>.jpg` rather than `_img_/<stem>.jpg`
#: (schema 72). `library_since`, `library_id` and `pack_name` are what
#: drawing_order sorts by.
_TO_RENDER = """m.id, m.pack_id, m.relative_path, m.ext, m.size_bytes, m.orientation, m.preview_stale,
               m.preview_by_name, m.preview_owed, p.stl_out_path, p.display_name AS pack_name,
               f.path AS library_path, COALESCE(f.read_only, 0) AS library_read_only,
               f.set_aside_at IS NOT NULL AS library_set_aside,
               f.id AS library_id, COALESCE(f.thumbnails_started_at, f.added_at) AS library_since"""

#: The order the backfill draws in: the libraries in the order the WebUI draws
#: them (library_db.library_folders_to_render), then each library's packs by
#: name as the library page sorts them, then each pack's models by path as its
#: page lists them. The ids settle ties, so two passes agree.
_DRAWING_ORDER = (
    "COALESCE(f.thumbnails_started_at, f.added_at), f.id, p.display_name COLLATE NOCASE, p.id, m.relative_path, m.id"
)

_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def drawing_order(model: sqlite3.Row) -> tuple:
    """_DRAWING_ORDER as a sort key, for a row of _TO_RENDER: for a list
    joined from two queries, which SQLite cannot sort as one. It sorts
    as SQLite does: NULL first, NOCASE folding only A to Z, and text by
    its UTF-8 bytes, whose order is that of the code points Python
    compares."""
    since, library = model["library_since"], model["library_id"]
    return (
        since is not None,
        since or "",
        library is not None,
        library or 0,
        model["pack_name"].translate(_ASCII_LOWER),
        model["pack_id"],
        model["relative_path"],
        model["id"],
    )


def model_to_render(conn: sqlite3.Connection, model_id: int) -> sqlite3.Row | None:
    """One model as list_models_missing_thumbnails gives it, read again:
    where its file is now, which the backfill renders it from rather than
    from its list, days old at the target library - a pack renamed,
    recategorized or merged meanwhile has moved it. None when its row is
    gone. Primary keys all the way.

    And `stopped_before`: how many times the machine stopped while it was
    drawn, as its failure counts them, before this pass marks it
    (mark_thumbnail_attempt); a model stopped before is drawn alone
    (thumbnailing._fits_beside). And `has_thumbnail`: it may have been
    drawn since the list was made."""
    return conn.execute(
        f"""
        SELECT {_TO_RENDER},
               COALESCE((SELECT tf.interruptions FROM main.thumbnail_failures tf WHERE tf.model_id = m.id), 0)
                   AS stopped_before,
               EXISTS (SELECT 1 FROM images.thumbnails t INDEXED BY idx_thumbnails_present
                       WHERE t.model_id = m.id) AS has_thumbnail
        FROM models m
        JOIN packs p ON p.id = m.pack_id
        LEFT JOIN library_folders f ON f.id = p.folder_id
        WHERE m.id = ?
        """,
        (model_id,),
    ).fetchone()


def models_beside(conn: sqlite3.Connection, pack_id: int, relative_path: str) -> list[sqlite3.Row]:
    """(id, relative_path, preview_by_name) of every model of the pack
    directly in `relative_path`'s folder, that model among them: the
    models whose previews share its `_img_`. One range on the (pack_id,
    relative_path) index, then the folder's own rows, not those of a
    folder inside it."""
    folder, slash, _name = relative_path.rpartition("/")
    if slash:
        rows = conn.execute(
            "SELECT id, relative_path, preview_by_name FROM models "
            "WHERE pack_id = ? AND relative_path >= ? AND relative_path < ?",
            (pack_id, folder + "/", folder + "0"),
        ).fetchall()
        return [row for row in rows if row["relative_path"].rpartition("/")[0] == folder]
    return conn.execute(
        "SELECT id, relative_path, preview_by_name FROM models WHERE pack_id = ? AND instr(relative_path, '/') = 0",
        (pack_id,),
    ).fetchall()


def shares_its_preview(conn: sqlite3.Connection, model: sqlite3.Row, renderable: Collection[str]) -> bool:
    """Whether another model in `model`'s folder, of its stem and of a
    format that draws (`renderable`), has its preview named by the stem,
    as `TESTA2.obj` beside `TESTA2.stl`: the two would have one
    `_img_/<stem>.jpg`. `model` itself is a row with its `pack_id` and
    `relative_path`. Asked by name_first_preview as a model is drawn; a
    restore's shrink asks it of whole packs (models_sharing_previews)."""
    stem_named = [
        row["relative_path"]
        for row in models_beside(conn, model["pack_id"], model["relative_path"])
        if not row["preview_by_name"] and row["relative_path"].rpartition(".")[2].lower() in renderable
    ]
    return previews_folder.shares_a_stem(model["relative_path"], stem_named)


def models_sharing_previews(conn: sqlite3.Connection, pack_id: int, renderable: Collection[str]) -> set[int]:
    """shares_its_preview asked of a whole pack at once: the ids of its
    models of a format that draws (`renderable`), their preview named by
    the stem, beside another such of their stem. One read of the pack's
    rows, for a restore's shrink: asked model by model, two libraries'
    687,087 took 131 s, a folder of thousands read thousands of times."""
    groups: dict[tuple[str, str], list[int]] = {}
    for row in conn.execute(
        "SELECT id, relative_path FROM models WHERE pack_id = ? AND preview_by_name = 0", (pack_id,)
    ):
        if row["relative_path"].rpartition(".")[2].lower() in renderable:
            groups.setdefault(previews_folder.stem_of(row["relative_path"]), []).append(row["id"])
    return {model_id for ids in groups.values() if len(ids) > 1 for model_id in ids}


def name_first_preview(
    conn: sqlite3.Connection, model: sqlite3.Row, renderable: Collection[str]
) -> sqlite3.Row:
    """`model`, a row as model_to_render gives it, with its preview named
    as it is about to be drawn (schema 72): by its whole name when it has
    no thumbnail yet and another model in its folder of its stem, of a
    format that draws (`renderable`), has its preview named by the stem -
    as `TESTA2.obj` beside `TESTA2.stl` - the row is written, and read
    again.

    So of two drawn for the first time together, the first handed out is
    named by its whole name and the second keeps the stem's, whatever
    order they finish in. A model drawn before keeps the name its
    preview has, so a file put beside it later never moves its picture;
    and one whose thumbnail was let go - its file changed, or it is to be
    drawn again - keeps it too while the others there are named by
    theirs. Two drawn before that share a picture are sorted out by
    execution/shared_previews.py."""
    if model["preview_by_name"]:
        return model
    if conn.execute("SELECT 1 FROM images.thumbnails WHERE model_id = ?", (model["id"],)).fetchone():
        return model
    if not shares_its_preview(conn, model, renderable):
        return model
    with conn:
        conn.execute("UPDATE models SET preview_by_name = 1 WHERE id = ?", (model["id"],))
    return model_to_render(conn, model["id"]) or model


def list_models_owing_previews(
    conn: sqlite3.Connection, exts: tuple[str, ...], folder_id: int | None = None
) -> list[sqlite3.Row]:
    """Models that have their thumbnail and owe a full-size preview,
    rendered while their library was read-only (schema 41), in a library
    that is writable now - as state() last found it: not read-only, there,
    and not set aside. The thumbnail backfill renders them again, while
    previews are on, to write the preview. Through the partial index,
    which holds only these. Not in a library whose thumbnails are held: an
    owed preview is a render too. `folder_id`: one library's, and in the
    order list_models_missing_thumbnails gives."""
    placeholders = ",".join("?" * len(exts))
    one_library = "" if folder_id is None else "AND p.folder_id = ?"
    return conn.execute(
        f"""
        SELECT {_TO_RENDER}
        FROM models m INDEXED BY idx_models_preview_owed
        JOIN packs p ON p.id = m.pack_id
        JOIN library_folders f ON f.id = p.folder_id
        WHERE m.preview_owed = 1 AND m.ext IN ({placeholders}) AND p.missing_since IS NULL
          AND f.read_only = 0 AND f.unavailable_since IS NULL AND f.set_aside_at IS NULL
          AND NOT {thumbnails_wait_sql("f")} {one_library}
        ORDER BY {_DRAWING_ORDER}
        """,
        (*exts, *(() if folder_id is None else (folder_id,))),
    ).fetchall()


def count_previews_owed(conn: sqlite3.Connection, folder_id: int) -> int:
    """How many full-size previews one library owes (schema 41), writable
    now or not, a pack whose folder is gone not counted."""
    return conn.execute(
        """
        SELECT COUNT(*) FROM models m INDEXED BY idx_models_preview_owed
        WHERE m.preview_owed = 1
          AND m.pack_id IN (SELECT id FROM packs WHERE folder_id = ? AND missing_since IS NULL)
        """,
        (folder_id,),
    ).fetchone()[0]


#: The packs whose folder is gone, through the partial index that holds
#: only them (schema 46's idx_packs_missing): few, and none at all on most
#: days, so asking costs next to nothing.
_GONE_PACKS = "SELECT id FROM packs INDEXED BY idx_packs_missing WHERE missing_since IS NOT NULL"


def count_models_missing_thumbnails(
    conn: sqlite3.Connection, exts: tuple[str, ...], *, drawing: int | None = None
) -> int:
    """How many rows the query above would return, without building them.
    A finished run says how much rendering it just handed to the
    thumbnail slot, and at target scale that answer is 635,230 rows
    nobody wants materialised to be counted. INDEXED BY for the reason
    list_models_missing_thumbnails gives.

    Without the libraries whose thumbnails are held, as the query above:
    their packs as one set, built once, and empty while nothing is held,
    so the count costs what it did. Nor those whose failure stands, as
    the query above."""
    placeholders = ",".join("?" * len(exts))
    return conn.execute(
        f"""
        SELECT COUNT(*)
        FROM models m
        LEFT JOIN images.thumbnails t INDEXED BY idx_thumbnails_present ON t.model_id = m.id
        WHERE t.model_id IS NULL AND m.ext IN ({placeholders})
          AND m.pack_id NOT IN (
            SELECT p.id FROM packs p JOIN library_folders f ON f.id = p.folder_id
            WHERE {thumbnails_wait_sql("f")}
            UNION ALL {_GONE_PACKS}
          )
          AND NOT {failure_stands_sql(drawing)}
        """,
        exts,
    ).fetchone()[0]


def pack_models_to_draw(
    conn: sqlite3.Connection, pack_id: int, exts: tuple[str, ...], *, drawing: int | None = None
) -> list[int]:
    """The ids of one pack's models the next backfill would draw: no
    thumbnail, a format it draws, no failure that stands - nor one
    refused for its size while its file is the one refused, which every
    pass refuses again without reading it. For Read again, which hands
    them to the backfill and says how many, and for the pack page, whose
    cells for them ask for themselves until they are drawn. Whether the
    pack's library's thumbnails wait is the caller's to say, so not asked
    here."""
    placeholders = ",".join("?" * len(exts))
    return [
        row[0]
        for row in conn.execute(
            f"""
            SELECT m.id
            FROM models m
            LEFT JOIN images.thumbnails t INDEXED BY idx_thumbnails_present ON t.model_id = m.id
            WHERE m.pack_id = ? AND t.model_id IS NULL AND m.ext IN ({placeholders})
              AND NOT {failure_stands_sql(drawing)}
              AND NOT EXISTS (SELECT 1 FROM main.thumbnail_failures tf
                  JOIN main.pack_files tpf ON tpf.pack_id = m.pack_id AND tpf.relative_path = m.relative_path
                  WHERE tf.model_id = m.id AND tf.reason = 'too_large' AND tf.sha256 = tpf.sha256)
            ORDER BY m.id
            """,
            (pack_id, *exts),
        )
    ]


def thumbnail_debt(conn: sqlite3.Connection, exts: tuple[str, ...], folder_id: int | None = None) -> tuple[int, int]:
    """(owed, failed): renderable models with no thumbnail, split by whether a
    failure is recorded for them - in one library, or in all when `folder_id` is
    None.

    What the library import's thumbnail stage is still owed, which is not the
    backfill's own question above. The backfill attempts a model with a recorded
    failure again until the failure stands (see record_thumbnail_failure), and a
    change to the drawing asks for it again - so counting those as "still to render"
    meant a stage that could never read done: one library carries thousands of files
    no renderer will ever draw (PNGs named .stl, .max files saved without a
    preview). A model with a failure has been attempted; it is owed nothing more
    than the next pass's retry.

    One pass over the same index the count above uses, with the failure
    table probed by its primary key.

    A pack whose folder is gone owes nothing: the import's thumbnail stage would
    never read done while one was in the library."""
    placeholders = ",".join("?" * len(exts))
    of_library, params = (f"AND m.pack_id NOT IN ({_GONE_PACKS})", exts) if folder_id is None else (
        "AND m.pack_id IN (SELECT id FROM packs WHERE folder_id = ? AND missing_since IS NULL)",
        (*exts, folder_id),
    )
    owed, failed = conn.execute(
        f"""
        SELECT COALESCE(SUM(f.model_id IS NULL), 0), COALESCE(SUM(f.model_id IS NOT NULL), 0)
        FROM models m
        LEFT JOIN images.thumbnails t INDEXED BY idx_thumbnails_present ON t.model_id = m.id
        LEFT JOIN thumbnail_failures f ON f.model_id = m.id
        WHERE t.model_id IS NULL AND m.ext IN ({placeholders}) {of_library}
        """,
        params,
    ).fetchone()
    return owed, failed


def get_first_thumbnailed_model_id(conn: sqlite3.Connection, pack_id: int) -> int | None:
    """The pack's representative image: its alphabetically first
    thumbnailed model.

    Not `MIN(m.id)`: `models.id` follows the order
    execution/pack_scan.py's os.walk produced, which is filesystem order
    and not name order - so a pack whose three files are named `01-…`,
    `02-…` and `03-…` could show the LAST of the three.

    **This rule and pack_list_stats' must stay identical**, which is why
    that one moved with it. Carrying two rules would show a different
    image on a pack's card and its detail page - they once disagreed for
    142 of 246 packs.

    Plain path order rather than the digit-aware human order
    execution/covers.py uses, because this has to be expressible inside
    pack_list_stats' single query. For the case that motivated it -
    zero-padded `01-`/`02-`/`03-` prefixes, which is how these packs are
    really named - the two agree.

    A model found corrupted is passed over: its picture is its sound
    part, which shows it as sound.
    """
    row = conn.execute(
        f"""
        SELECT m.id AS id FROM models m
        JOIN thumbnails t ON t.model_id = m.id
        WHERE m.pack_id = ? AND {not_corrupted_sql("t.model_id")}
        ORDER BY m.relative_path
        LIMIT 1
        """,
        (pack_id,),
    ).fetchone()
    return row["id"] if row is not None else None


def thumbnailed_models(conn: sqlite3.Connection, pack_id: int) -> list[sqlite3.Row]:
    """(id, relative_path, preview_by_name, generated_at) of every model of one pack that has its
    thumbnail and owes no full-size preview - the models whose render is in an `_img_` folder
    beside them, which the cover picker offers. A model rendered while its library was read-only
    has only the thumbnail until the backfill writes the rest. A model found corrupted is left
    out."""
    return conn.execute(
        f"""
        SELECT m.id AS id, m.relative_path AS relative_path, m.preview_by_name AS preview_by_name,
               t.generated_at AS generated_at FROM models m
        JOIN thumbnails t ON t.model_id = m.id
        WHERE m.pack_id = ? AND m.preview_owed = 0 AND {not_corrupted_sql("t.model_id")}
        """,
        (pack_id,),
    ).fetchall()


def pack_list_stats(
    conn: sqlite3.Connection, pack_ids: Sequence[int], user_id: int | None = None
) -> dict[int, sqlite3.Row]:
    """Everything the pack list needs about a page of packs, in one query.

    The pack list used to run four queries per pack - 97 for a 24-pack
    page - and one of them was `len(list_models(conn, pack_id))`: a
    `SELECT *` materialising every column of every row into sqlite3.Row
    objects purely to call len() on the result. Measured against one
    library, a page of the 24 largest packs materialised 6,486 model rows
    and took 7.9 ms; this takes 1.5 ms and returns 24.

    **The query count was never the problem** - SQLite is in-process, so a
    query costs about 13 us, and keeping four per pack while replacing
    only the `SELECT *` with a COUNT already reached 1.30 ms. What matters
    is that the old shape's cost scaled with the *contents* of the packs
    on the page rather than with the page size, which does not survive
    contact with the target library.

    No thumbnail count, and no join. A card that said "N model(s), M
    thumbnailed" would need a LEFT JOIN from every model on the page into
    `thumbnails` - one probe per model, landing on leaves full of image
    bytes. The number helps nobody on a card, so the card does not show
    it; the CLI's `library` listing, which prints it, asks
    thumbnail_counts_by_pack. So there is no models join and no GROUP BY
    that folds 209,943 rows back into 24: every column is now a per-pack
    scalar, and the model count is one covering-index count. The first
    page of "sort by models" at a library whose 24 packs hold those
    209,943 models went from 183 ms to 5.4 ms.

    - A pack with zero models still returns a row (model_count 0): the
      packs are the rows, and nothing here can filter one out.
    - `pack_covers` is keyed by pack_id, so its LEFT JOIN cannot fan out.
    - `size_bytes` is common.pack_size_sql, the same fragment the Size
      sort orders by, so the column and its order cannot disagree.
    - `favorited` is pack-level only, matching pack_marks_for_user's
      contract: a favorite on one of the pack's MODELS is not the pack
      itself being favorited. user_id=None means "no user" and yields 0,
      which is what the CLI's `library` listing needs.
    """
    if not pack_ids:
        return {}
    placeholders = ",".join("?" * len(pack_ids))
    # Wrapped once, for the moment the card's borrowed thumbnail was
    # drawn: one seek on the model the inner query chose, rather than
    # choosing it twice, and in the index that holds the moment, never on
    # a page of image bytes. MATERIALIZED, or SQLite flattens it and picks
    # the model twice.
    rows = conn.execute(
        f"""
        WITH s AS MATERIALIZED (
        SELECT
            p.id AS pack_id,
            -- Counted out of idx_models_pack_ext_size alone.
            (SELECT COUNT(*) FROM models m WHERE m.pack_id = p.id) AS model_count,
            -- The same rule as get_first_thumbnailed_model_id above, and
            -- it has to be: the card and the detail page must name the
            -- same model. It walks the models in path order and stops at
            -- the first with a thumbnail - LIMIT 1, a single indexed row,
            -- whatever the pack holds. The only read of `thumbnails` left
            -- in this query. Not a corrupted one.
            (
                SELECT m2.id FROM models m2
                JOIN thumbnails t2 ON t2.model_id = m2.id
                WHERE m2.pack_id = p.id AND {not_corrupted_sql("t2.model_id")}
                ORDER BY m2.relative_path
                LIMIT 1
            ) AS thumb_model_id,
            pc.generated_at IS NOT NULL AS has_cover,
            -- When it was drawn, which every page puts in the cover's
            -- address.
            pc.generated_at AS cover_generated_at,
            -- NULL unless the cover came from a video, and the card only
            -- reads it to decide whether to offer the hover panel a
            -- <video> as well as an <img>.
            pc.video_path AS cover_video_path,
            (SELECT COUNT(*) FROM pack_missing_files pmf WHERE pmf.pack_id = p.id) AS missing_file_count,
            -- NULL until the content index has finished the pack; the
            -- list view draws that as unknown, never as 0. The grid does
            -- not draw it at all (owner, 2026-09-26).
            {pack_size_sql("p")} AS size_bytes,
            EXISTS(
                SELECT 1 FROM user_marks um
                WHERE um.pack_id = p.id AND um.user_id = ? AND um.kind = 'favorite'
            ) AS favorited,
            -- This reader's own pack-level mark, the state the pack
            -- page's Wishlist button shows and the list view's does.
            EXISTS(
                SELECT 1 FROM user_marks um
                WHERE um.pack_id = p.id AND um.user_id = ? AND um.kind = 'wishlist'
            ) AS wishlisted,
            -- The badge's count,
            -- from the corrupted rows once, towards their packs: from
            -- each pack to its models, the 24 largest packs walk 209,943.
            COALESCE(cc.n, 0) AS corrupted_count
        FROM packs p
        LEFT JOIN pack_covers pc ON pc.pack_id = p.id
        LEFT JOIN (
            SELECT m.pack_id, COUNT(*) AS n FROM {CORRUPTED_MODELS_SQL}
            WHERE c.kind IS NOT NULL GROUP BY m.pack_id
        ) cc ON cc.pack_id = p.id
        WHERE p.id IN ({placeholders})
        )
        SELECT s.*, (
            SELECT ts.generated_at FROM thumbnails ts INDEXED BY idx_thumbnails_present
            WHERE ts.model_id = s.thumb_model_id
        ) AS thumb_generated_at
        FROM s
        """,
        [user_id, user_id, *pack_ids],
    ).fetchall()
    return {row["pack_id"]: row for row in rows}


def thumbnail_counts_by_pack(conn: sqlite3.Connection) -> dict[int, int]:
    """How many of each pack's models have a thumbnail, for the whole
    library in one query - the CLI's `library` listing, the one place
    that still prints the number (the pack card dropped it). A pack with
    no thumbnails is absent, not 0. INDEXED BY for the reason
    list_models_missing_thumbnails gives."""
    return dict(
        conn.execute(
            "SELECT m.pack_id, COUNT(*) FROM models m "
            "JOIN images.thumbnails t INDEXED BY idx_thumbnails_present ON t.model_id = m.id "
            "GROUP BY m.pack_id"
        ).fetchall()
    )


def get_thumbnail_generated_at(
    conn: sqlite3.Connection, model_id: int, *, include_hidden: bool = True
) -> str | None:
    """The thumbnail's validator, without reading the BLOB beside it.

    Exists so webui/routes_library.py can answer a conditional request at
    the cost of one indexed lookup - thumbnails are stored inline and a
    pack list is 24 of them, so fetching the bytes only to discard them
    is the expensive half of the request.

    It doubles as the ETag. generated_at is written by record_thumbnail,
    and record_thumbnail is INSERT OR IGNORE, so on the normal path it
    never changes for a model - but a whole-library re-render replaces
    the row behind an unchanged URL, and then this is the ONLY thing that
    tells a client its copy is stale. That is why the endpoint sends a
    freshness window and a validator rather than `immutable`.
    """
    # The visibility check rides in this query rather than in a second
    # one before it: a viewer's pack list is 24 of these, and paying an
    # extra round trip per thumbnail to answer a question this JOIN can
    # answer would be the wrong half of the request to add work to. A
    # hidden pack's thumbnail is then indistinguishable from a model
    # that has none, which is the same 404 by design.
    join = "" if include_hidden else "JOIN models m ON m.id = t.model_id JOIN packs p ON p.id = m.pack_id"
    where = "" if include_hidden else f"AND {visible_to_viewers_sql()}"
    row = conn.execute(
        f"SELECT t.generated_at FROM thumbnails t {join} WHERE t.model_id = ? {where}", (model_id,)
    ).fetchone()
    return row["generated_at"] if row else None


def get_thumbnail_data(conn: sqlite3.Connection, model_id: int) -> bytes | None:
    row = conn.execute("SELECT thumbnail_data FROM thumbnails WHERE model_id = ?", (model_id,)).fetchone()
    return row["thumbnail_data"] if row else None


# --- pack covers (architecture.md, "Pack covers") ---


def set_pack_cover(
    conn: sqlite3.Connection,
    pack_id: int,
    relative_path: str,
    source: str,
    source_sha1: str,
    video_path: str | None = None,
) -> bool:
    """Records WHICH image is this pack's cover. Returns True when the
    row actually changed, which is the caller's cue that a render is due.

    Two rules live here rather than in the caller, so they hold no
    matter who writes:

    - **An 'admin' cover is never overwritten by an automatic one.**
      reconcile re-derives 'named'/'only_image' on every run over the
      whole library; without this, a person's choice would survive
      exactly until the next reconcile.
    - **Changing the path, the bytes or the video clears the rendered
      thumbnail.**
      The blob is derived from that file; leaving it in place would
      serve the old image from a row that claims to describe the new
      one, and the endpoint's ETag comes from generated_at, so nothing
      downstream would notice.
    """
    existing = conn.execute("SELECT * FROM pack_covers WHERE pack_id = ?", (pack_id,)).fetchone()
    if existing is not None:
        if existing["source"] == "admin" and source != "admin":
            return False
        if (
            existing["relative_path"] == relative_path
            and existing["source"] == source
            and existing["source_sha1"] == source_sha1
            and existing["video_path"] == video_path
        ):
            return False
    with conn:
        conn.execute(
            """
            INSERT INTO pack_covers
                (pack_id, relative_path, source, source_sha1, generated_at, video_path)
            VALUES (?, ?, ?, ?, NULL, ?)
            ON CONFLICT(pack_id) DO UPDATE SET
                relative_path = excluded.relative_path,
                source = excluded.source,
                source_sha1 = excluded.source_sha1,
                video_path = excluded.video_path,
                generated_at = NULL
            """,
            (pack_id, relative_path, source, source_sha1, video_path),
        )
        # The bytes described the file that just stopped being the cover,
        # so they go with the generated_at above. The COVER's bytes: this
        # pack's models keep their thumbnails, which have nothing to do
        # with which image represents it.
        _forget_cover_images(conn, [pack_id])
    return True


def record_pack_cover_thumbnail(conn: sqlite3.Connection, pack_id: int, data: bytes) -> None:
    """UPDATE, not INSERT: the row is written by detection and only ever
    filled in here, so a cover whose row vanished (pack deleted, cover
    swept) must not be resurrected by a render that was already in
    flight.

    The bytes go to the attached store and the timestamp stays beside the
    row that owns them, in one transaction and in that order - the
    timestamp is what every reader tests for "is there a cover", so
    writing it first would advertise bytes that are not there yet.
    Nothing is written at all if the row has gone: `rowcount` on the
    UPDATE is what says so, which keeps the guard above true across the
    split rather than only in the half that kept it.
    """
    made = _now_iso()
    with conn:
        updated = conn.execute(
            "UPDATE pack_covers SET generated_at = ? WHERE pack_id = ?", (made, pack_id)
        ).rowcount
        if updated:
            # The same moment beside the bytes: a library restored without
            # them is told by its row naming another
            # (schema._reconcile_image_store step (d)).
            conn.execute(
                "INSERT OR REPLACE INTO images.pack_cover_images (pack_id, thumbnail_data, generated_at) "
                "VALUES (?, ?, ?)",
                (pack_id, data, made),
            )


def get_pack_cover(conn: sqlite3.Connection, pack_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM pack_covers WHERE pack_id = ?", (pack_id,)).fetchone()


def get_pack_cover_generated_at(
    conn: sqlite3.Connection, pack_id: int, *, include_hidden: bool = True
) -> str | None:
    """The cover's validator without its BLOB, same reasoning as
    get_thumbnail_generated_at - a pack list is 24 of these - and it
    carries the visibility check for the same reason too."""
    join = "" if include_hidden else "JOIN packs p ON p.id = c.pack_id"
    where = "" if include_hidden else f"AND {visible_to_viewers_sql()}"
    row = conn.execute(
        f"SELECT c.generated_at FROM pack_covers c {join} WHERE c.pack_id = ? {where}", (pack_id,)
    ).fetchone()
    return row["generated_at"] if row else None


def get_pack_cover_data(conn: sqlite3.Connection, pack_id: int) -> bytes | None:
    row = conn.execute(
        "SELECT thumbnail_data FROM images.pack_cover_images WHERE pack_id = ?", (pack_id,)
    ).fetchone()
    return row["thumbnail_data"] if row else None


def clear_pack_cover(conn: sqlite3.Connection, pack_id: int) -> None:
    with conn:
        conn.execute("DELETE FROM pack_covers WHERE pack_id = ?", (pack_id,))
        _forget_cover_images(conn, [pack_id])


def list_pack_covers_missing_thumbnail(
    conn: sqlite3.Connection, folder_id: int | None = None, *, pack_id: int | None = None
) -> list[sqlite3.Row]:
    """Detected covers that have not been rendered yet, with everything
    the renderer needs to find the file on disk - of one library, or of
    all when `folder_id` is None - or of the one pack `pack_id` names.

    `video_path` included because a video cover's image does not exist
    until something extracts it: the backfill has to make the poster
    before it can render it (execution/covers.py's _ensure_poster)."""
    of_library, params = ("", ()) if folder_id is None else ("AND p.folder_id = ?", (folder_id,))
    if pack_id is not None:
        of_library, params = of_library + " AND c.pack_id = ?", (*params, pack_id)
    return conn.execute(
        f"""
        SELECT c.pack_id, c.relative_path, c.video_path, p.display_name, p.stl_out_path
        FROM pack_covers c
        JOIN packs p ON p.id = c.pack_id
        WHERE c.generated_at IS NULL {of_library}
        ORDER BY c.pack_id
        """,
        params,
    ).fetchall()


def count_pack_covers(conn: sqlite3.Connection, folder_id: int) -> tuple[int, int]:
    """(with a picture, with a cover) of one library's packs: those whose
    cover is detected - a picture of their own, or one an admin chose -
    and of them, those it is drawn for, which is what a card shows; the
    rest show a model's thumbnail (the Libraries page's covers line)."""
    return tuple(
        conn.execute(
            "SELECT COUNT(*), COUNT(c.generated_at) FROM pack_covers c JOIN packs p ON p.id = c.pack_id "
            "WHERE p.folder_id = ?",
            (folder_id,),
        ).fetchone()
    )


def model_list_digests(conn: sqlite3.Connection, pack_ids: Iterable[int]) -> dict[int, str]:
    """One digest per pack of its models - their paths inside the pack and
    their sizes, sorted - for the packs that have any. Two packs with the same
    digest hold the same models: one pack, kept in two libraries. A pack with
    no models has no digest, so two of them are never taken for one."""
    digests: dict[int, str] = {}
    for chunk in _chunked(sorted(set(pack_ids))):
        rows = conn.execute(
            f"SELECT pack_id, relative_path, size_bytes FROM models WHERE pack_id IN ({','.join('?' * len(chunk))}) "
            "ORDER BY pack_id, relative_path",
            chunk,
        )
        for pack_id, models in itertools.groupby(rows, key=lambda row: row[0]):
            digest = hashlib.sha1()
            for _, relative_path, size_bytes in models:
                digest.update(f"{relative_path}\0{size_bytes}\n".encode("utf-8", "surrogateescape"))
            digests[pack_id] = digest.hexdigest()
    return digests


def shared_among_packs(conn: sqlite3.Connection, picks: Iterable[tuple[int, str]]) -> frozenset[str]:
    """The sha1s of `picks` - (pack_id, sha1) - that more than one pack
    has, counting packs that hold the same models as one
    (model_list_digests). The vendor-logo rule's count, for both of its
    callers: without the second half, adding a library that repeats some
    packs of another took the automatic cover off every one of them, the
    copy already in the collection included."""
    by_sha1: dict[str, set[int]] = {}
    for pack_id, sha1 in picks:
        by_sha1.setdefault(sha1, set()).add(pack_id)
    suspects = {sha1: packs for sha1, packs in by_sha1.items() if len(packs) > 1}
    if not suspects:
        return frozenset()
    digests = model_list_digests(conn, itertools.chain.from_iterable(suspects.values()))
    return frozenset(
        sha1 for sha1, packs in suspects.items() if len({digests.get(pack_id, pack_id) for pack_id in packs}) > 1
    )


def automatic_covers_of_others(
    conn: sqlite3.Connection, source_sha1: str, pack_id: int, exempt_sources: Collection[str]
) -> list[sqlite3.Row]:
    """The other packs whose automatic cover is these bytes - `pack_id`
    and `display_name`, by name - for one pack read again
    (execution/reconcile.py, read_pack_again): the picks it can compare
    its own with, short of a whole reading. A source in `exempt_sources`
    is never counted, as in the sweep below."""
    placeholders = ",".join("?" * len(exempt_sources))
    return conn.execute(
        f"""
        SELECT c.pack_id, p.display_name FROM pack_covers c JOIN packs p ON p.id = c.pack_id
        WHERE c.source_sha1 = ? AND c.pack_id != ? AND c.source NOT IN ({placeholders})
        ORDER BY p.display_name, c.pack_id
        """,
        (source_sha1, pack_id, *exempt_sources),
    ).fetchall()


def file_content(conn: sqlite3.Connection, pack_id: int, relative_path: str) -> tuple[bytes, int] | None:
    """One file of a pack as the content index has it, its SHA-256 and
    size; None when the index has no such file, or no hash for it."""
    row = conn.execute(
        "SELECT sha256, size_bytes FROM pack_files WHERE pack_id = ? AND relative_path = ?",
        (pack_id, relative_path),
    ).fetchone()
    return (row[0], row[1]) if row is not None and row[0] is not None else None


def other_packs_with_content(conn: sqlite3.Connection, pack_id: int, sha256: bytes, size: int) -> list[sqlite3.Row]:
    """The other packs the content index has these bytes in, under any
    name, as automatic_covers_of_others gives them: a picture no pack has
    for its cover, since a reading of the library found it in several, is
    still in each."""
    return conn.execute(
        """
        SELECT DISTINCT o.pack_id, p.display_name FROM pack_files o INDEXED BY idx_pack_files_sha256
        JOIN packs p ON p.id = o.pack_id
        WHERE o.sha256 = ? AND o.size_bytes = ? AND o.pack_id != ?
        ORDER BY p.display_name, o.pack_id
        """,
        (sha256, size, pack_id),
    ).fetchall()


def drop_automatic_covers(
    conn: sqlite3.Connection, pack_ids: Collection[int], source_sha1: str, exempt_sources: Collection[str]
) -> int:
    """Drops these packs' automatic covers of these bytes, as the
    vendor-logo sweep below would once another pack picked them too, and
    returns how many went (execution/covers.detect_cover)."""
    if not pack_ids:
        return 0
    with conn:
        return conn.execute(
            f"""
            DELETE FROM pack_covers WHERE source_sha1 = ?
              AND pack_id IN ({",".join("?" * len(pack_ids))})
              AND source NOT IN ({",".join("?" * len(exempt_sources))})
            """,
            (source_sha1, *pack_ids, *exempt_sources),
        ).rowcount


def delete_duplicate_automatic_covers(conn: sqlite3.Connection, exempt_sources: Collection[str]) -> int:
    """Drops every automatically-chosen cover whose bytes are also some
    other pack's, and returns how many rows went.

    The vendor-logo sweep, applied to rows that are already written. The
    rule itself and the reasoning behind it live in
    execution/covers.py's shared_cover_sha1s - including why it must be
    decided over a finished set and never incrementally - and
    `exempt_sources` is passed in from covers.SWEEP_EXEMPT_SOURCES rather
    than written here as a literal, so the two paths cannot come to
    disagree about which sources are spared.

    Written as "everything except the exemptions" rather than as a list
    of the rules it covers, so a rule added later is swept by default
    instead of silently escaping a list nobody remembered to extend.

    **This is the after-the-fact path, and the narrow one.** A caller
    holding the whole library decides before writing - see
    execution/reconcile.py - which reaches the same end state without
    inserting rows in order to delete them again. What is left for this
    is the caller that has only one pack in hand and cannot know whether
    its bytes are shared: the runner's accept path, and the WebUI's
    clear-cover action.
    """
    placeholders = ",".join("?" * len(exempt_sources))
    exempt = tuple(exempt_sources)
    with conn:
        picks = [
            (row[0], row[1])
            for row in conn.execute(
                f"""
                SELECT pack_id, source_sha1 FROM pack_covers
                WHERE source NOT IN ({placeholders})
                  AND source_sha1 IN (
                      SELECT source_sha1 FROM pack_covers
                      WHERE source NOT IN ({placeholders})
                      GROUP BY source_sha1
                      HAVING COUNT(*) > 1
                  )
                """,
                exempt + exempt,
            )
        ]
        shared = shared_among_packs(conn, picks)
        swept = [pack_id for pack_id, sha1 in picks if sha1 in shared]
        # Named first, deleted second: once the rows are gone there is no
        # way left to work out whose bytes to free.
        _forget_cover_images(conn, swept)
        deleted = 0
        for chunk in _chunked(swept):
            deleted += conn.execute(
                f"DELETE FROM pack_covers WHERE pack_id IN ({','.join('?' * len(chunk))})", chunk
            ).rowcount
        return deleted
