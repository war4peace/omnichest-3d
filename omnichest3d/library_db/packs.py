"""Packs and the models inside them: recording an accepted unit,
adopting one reconcile found, renaming, hiding, categorising, merging
and deleting.

The `packs` row is the identity of everything else in the database, so
this module is where the conflict rules live - a duplicate `unit_id` or
`stl_out_path` raises rather than silently attaching new content to an
old row.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath


from omnichest3d import daz_pictures, previews_folder
from omnichest3d.constants import MODEL_EXTS, RESIN_NAME_SIGNAL, RESIN_PROJECT_EXTS
from omnichest3d.execution.pack_scan import PackScan
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.paths import category_key, category_of_pack_path, is_unsorted

from omnichest3d.library_db.common import (
    _chunked,
    _delete_units_not_in,
    _now_iso,
    keep_pack_size,
    logger,
    visible_to_viewers_sql,
)
from omnichest3d.library_db import handover, import_changes, tags
from omnichest3d.library_db.folders import folder_of_path_sql
from omnichest3d.library_db.images import _forget_cover_images, _forget_model_images, _forget_pack_images
from omnichest3d.library_db.originals import preview_is_authors


def detect_resin_signal_from_names(
    pack_name: str, entry_names: Iterable[str], file_exts: Iterable[str]
) -> bool:
    """Resin detection, taking already-collected names rather than
    walking a directory itself - so a caller that already walked the tree
    doesn't pay for a second walk just to get this answer. Both callers
    are now that shape: reconcile and the runner's accept path each make
    exactly one execution/pack_scan.py walk and feed it from there. The
    directory-walking wrapper this was split out of is gone.

    `entry_names` must include DIRECTORY names as well as file names,
    not files only. This is the whole reason the two arguments are
    separate rather than one list of paths: the "supported" signal is
    very often carried by a folder ("Presupported/") holding
    plainly-named STLs, and a files-only refactor would silently lose
    every one of those. `file_exts` is files only (lowercased, no dot),
    since a *directory* named "foo.lys" is not a resin project file.

    Both are consumed lazily and only as far as the first match, so
    passing generators keeps the early-exit behaviour this had when it
    walked the tree itself."""
    if RESIN_NAME_SIGNAL in pack_name.lower():
        return True
    for name in entry_names:
        if RESIN_NAME_SIGNAL in name.lower():
            return True
    for ext in file_exts:
        if ext in RESIN_PROJECT_EXTS:
            return True
    return False


class PackConflictError(Exception):
    """A packs row already claims the unit_id or the stl_out_path being
    inserted. Raised by BOTH writers of that table - adopt_pack and
    record_accepted_unit - always with the whole insert rolled back.

    Deliberately an error rather than a silent no-op: `INSERT OR IGNORE`
    cannot tell its caller that it recorded nothing, so the caller acts
    as though it had. In the runner's case that meant deleting the
    source archive - see record_accepted_unit."""


#: record_accepted_unit's default for `print_technology`: work it out
#: from the walk, as a reading does.
DETECT = object()


def record_accepted_unit(
    conn: sqlite3.Connection,
    run_id: str,
    unit_record: UnitRecord,
    scan: PackScan,
    *,
    print_technology=DETECT,
    chosen: bool = False,
) -> int:
    """Writes the packs row for a unit the runner has just categorized
    into stl_out, plus one models row per recognized model file beneath
    it, and returns the new pack's id.

    `print_technology` is what the pre-check's Tech cell showed for it
    ("resin", "fdm" or None), which the runner hands over because the pack
    gets what the cell shows. Left out, it is worked out from `scan` as a
    reading of the pack would.

    `chosen` says its folder's name is one a person typed in the
    pre-check's Pack name box (the destination's `hand_set`), so it is
    recorded as the name chosen for the pack (`chosen_name`), and the
    naming rules never rename it.

    `scan` is the caller's single walk of the destination tree
    (execution/pack_scan.py). Required, not optional, so that one walk
    serves everything a run asks of the tree. A default that walked when
    the argument was omitted would leave that hidden walk as the path
    every future caller gets. adopt_pack takes its model_rows from the
    caller's own walk too, so the two writers of `packs` match.

    Two downloads of one name are two downloads, so a unit_id an earlier
    run's pack holds does not refuse this one: the row takes an id of its
    own, `second_unit_id`, and find_pack_a_run_made finds it by either.

    Raises PackConflictError - with the whole insert rolled back - if
    another row already claims this stl_out_path, or this run has
    recorded this unit before. Both columns are UNIQUE, and this used to
    be `INSERT OR IGNORE` followed by recovering pack_id with
    `SELECT id FROM packs WHERE unit_id = ?`, which is the same
    misattachment hazard adopt_pack was written to avoid, reached from
    the other direction. A duplicate unit_id made
    the insert a no-op and the re-select hand back the OTHER pack's id,
    so every models row for the new content was filed under a row still
    pointing at the old stl_out_path - and the call RETURNED NORMALLY,
    so execution/runner.py went on to delete the source archive on the
    strength of it. (A duplicate stl_out_path was less bad and no
    clearer: the re-select found nothing and the row subscript raised
    TypeError.)

    That is reachable without anything exotic. The stl_out collision
    check is a check on the DESTINATION FOLDER, so a pack re-filed by
    hand inside stl_out, and not read since, leaves its old path free on
    the share and claimed by its row.

    Taking pack_id from cur.lastrowid removes the lookup that could
    return the wrong row. Raising removes the ambiguity for the caller,
    which cannot otherwise distinguish a genuine retry from a collision;
    runner.py's own try/except is the right handling, leaving the unit
    "extracted" with its source intact and retriable next run.

    INSERT OR IGNORE stays correct for the models loop: pack_id is
    already resolved, UNIQUE(pack_id, relative_path) is the only
    constraint left in play, and "add it if it isn't there" is the
    literal intent. Same split adopt_pack argues for.

    **display_name is the pack FOLDER's name, not unit_record's.** The
    two are different things: unit_record.display_name is what discovery
    read off the source in stl_dl, raw and pre-sanitization, and this
    used to write it here - so the WebUI showed
    "ShelterSlide+Under-Desk+Laptop+Bracket" for a folder that
    planning/destination.py had named "ShelterSlide Under Desk Laptop
    Bracket". 26 of 246 real rows were wrong; searching "under desk"
    found nothing, and the pack downloaded under the raw name too, since
    webui/routes_library.py builds the zip's filename and its internal
    root folder from this column.

    Reading it back off pack_dir rather than re-deriving it keeps this
    module from carrying a second copy of destination.py's strip chain
    that could drift from it, and makes this writer agree with
    adopt_pack, which has taken pack_dir.name from the start. A column
    with two writers that disagree is the exact failure mode
    execution/pack_scan.py exists to prevent for model enumeration.

    Nothing is lost: source_names holds the source paths, and the run
    report, the change journal and this function's own PackConflictError
    all keep using unit_record.display_name, because all three are
    naming the SOURCE.
    """
    pack_dir = Path(unit_record.destination_path)
    if print_technology is DETECT:
        detected_tech = (
            "resin"
            if detect_resin_signal_from_names(pack_dir.name, scan.entry_names, scan.file_exts)
            else None
        )
    else:
        if print_technology not in (None, "resin", "fdm", "both"):
            raise ValueError(f"not a print technology: {print_technology!r}")
        detected_tech = print_technology
    # Already filtered to MODEL_EXTS, and already excludes macOS metadata
    # wearing a model extension - `._Van Rack High Rear.stl` ends in .stl
    # and is a 178-byte AppleDouble resource fork. See
    # execution/pack_scan.py, which is the one place that rule lives now,
    # shared with reconcile.
    model_rows = scan.model_rows

    # The walk happens in the CALLER, before the transaction opens. It has
    # to stay outside: measured across all 246 real packs, the old in-here
    # walk ran to a 4,862 ms worst case (2,975 entries) against NFS, and
    # holding the write lock that long is what makes a concurrent write
    # fail - the busy timeout is 5,000 ms, so the largest pack already sat
    # at 97% of the window.
    #
    # A file appearing or vanishing between the caller's walk and this
    # insert would be missed, but the process extracted the pack moments
    # ago and nothing else writes there mid-run.

    try:
        with conn:
            cur = conn.execute(
                f"""
                INSERT INTO packs
                    (unit_id, display_name, kind, stl_out_path, source_names,
                     marketing_strings_db_version, run_id, accepted_at, print_technology,
                     source_hash, dest_manifest_hash, category, chosen_name, folder_id)
                VALUES (CASE WHEN EXISTS (SELECT 1 FROM packs WHERE unit_id = ? AND run_id <> ?)
                             THEN ? ELSE ? END,
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, {folder_of_path_sql("?")})
                """,
                (
                    unit_record.unit_id,
                    run_id,
                    second_unit_id(unit_record.unit_id, run_id),
                    unit_record.unit_id,
                    pack_dir.name,  # the folder IS the name - see the docstring
                    unit_record.kind,
                    str(pack_dir),
                    json.dumps(unit_record.sources),
                    unit_record.marketing_strings_db_version,
                    run_id,
                    _now_iso(),
                    detected_tech,
                    unit_record.source_hash,
                    unit_record.dest_manifest_hash,
                    category_of_pack_path(pack_dir),
                    pack_dir.name if chosen else None,
                    str(pack_dir),
                ),
            )
            pack_id = cur.lastrowid

            conn.executemany(
                """
                INSERT OR IGNORE INTO models (pack_id, relative_path, ext, size_bytes)
                VALUES (?, ?, ?, ?)
                """,
                [(pack_id, *row) for row in model_rows],
            )
    except sqlite3.IntegrityError as e:
        # Looked up only to NAME the conflict, and only after the
        # rollback - so these read committed rows, not the failed insert.
        clashes = []
        if (by_unit := find_pack_a_run_made(conn, run_id, unit_record.unit_id)) is not None:
            clashes.append(
                f"unit_id {unit_record.unit_id!r} is already recorded as "
                f"{by_unit['display_name']!r} at {by_unit['stl_out_path']!r}"
            )
        if (by_path := find_pack_by_stl_out_path(conn, str(pack_dir))) is not None:
            clashes.append(
                f"that path is already held by {by_path['display_name']!r} "
                f"(unit_id {by_path['unit_id']!r})"
            )
        raise PackConflictError(
            f"cannot record {unit_record.display_name!r} at {str(pack_dir)!r}: "
            + "; ".join(clashes or [str(e)])
            + ". Nothing was written, and this unit's source is left in place"
        ) from e

    return pack_id


def second_unit_id(unit_id: str, run_id: str) -> str:
    """The unit_id of a pack a run made from a download whose own id an
    earlier pack holds. A unit_id is the sha1 of a download's file names,
    so a later download of the same name has it too, whatever its content,
    and `packs.unit_id` is UNIQUE. The run tells the two apart: it files a
    unit once."""
    return f"{unit_id}-{run_id}"


def find_pack_by_stl_out_path(conn: sqlite3.Connection, stl_out_path: str) -> sqlite3.Row | None:
    """Location-based lookup, the counterpart to find_pack_by_source_hash
    (content) and find_pack_by_unit_id (identity). Used by
    execution/reconcile.py to answer its one question - "does the
    library already know about the folder sitting at this path?" -
    which is a question about a PLACE, so it must be asked by place."""
    return conn.execute("SELECT * FROM packs WHERE stl_out_path = ?", (stl_out_path,)).fetchone()


def adopt_pack(
    conn: sqlite3.Connection,
    *,
    unit_id: str,
    display_name: str,
    stl_out_path: str,
    run_id: str,
    accepted_at: str,
    print_technology: str | None,
    dest_manifest_hash: str | None,
    model_rows: Sequence[tuple[str, str, int]],
) -> int:
    """Records a pack that already exists in stl_out but has no packs row
    - see execution/reconcile.py for why 216 real packs were in that
    state. `model_rows` is (relative_path, ext, size_bytes), already
    filtered to MODEL_EXTS by the caller's own single directory walk.

    Deliberately NOT implemented by calling record_accepted_unit, and the
    reason is specific rather than stylistic: the two decide adopt-vs-skip
    by different keys - reconcile by stl_out_path, record_accepted_unit by
    unit_id. Repoint OMNICHEST_STL_OUT_PATH and every pack's absolute path
    is new while its path-derived unit_id is not, so the path check finds
    no row and the insert still collides on UNIQUE(unit_id). This function
    was where taking pack_id from cur.lastrowid, rather than recovering it
    with a re-SELECT that can hand back the wrong row, was first argued;
    record_accepted_unit is built the same way now, and both raise
    PackConflictError instead of silently recording nothing. They stay
    separate because an adopted row is a different KIND of row (see below),
    not because of how the id is recovered.

    INSERT OR IGNORE is still correct for the models loop below:
    pack_id is already resolved, UNIQUE(pack_id, relative_path) is the
    only constraint in play, and "add it if it isn't there" is the
    literal intent. There is no identity being masked.

    kind/source_names/source_hash are fixed here rather than being
    parameters - they are what "adopted" MEANS, and keeping them out of
    the signature makes it impossible to record a half-adopted row.
    source_hash is NULL because it hashes the SOURCE ARCHIVE's bytes
    (execution/signatures.py's hash_source), and an adopted pack's
    source archive was deleted long ago. Never substitute the
    destination manifest_hash for it: signatures.py's own docstring
    states the two are not comparable, and a false source_hash match
    means find_pack_by_source_hash reports ALREADY_IN_LIBRARY for
    unrelated content - which makes a real run DELETE that source
    archive.

    Raises PackConflictError (with the whole insert rolled back) on
    either UNIQUE violation.
    """
    try:
        with conn:
            cur = conn.execute(
                f"""
                INSERT INTO packs
                    (unit_id, display_name, kind, stl_out_path, source_names,
                     marketing_strings_db_version, run_id, accepted_at, print_technology,
                     source_hash, dest_manifest_hash, category, folder_id)
                VALUES (?, ?, 'adopted', ?, '[]', NULL, ?, ?, ?, NULL, ?, ?, {folder_of_path_sql("?")})
                """,
                (
                    unit_id,
                    display_name,
                    stl_out_path,
                    run_id,
                    accepted_at,
                    print_technology,
                    dest_manifest_hash,
                    category_of_pack_path(stl_out_path),
                    stl_out_path,
                ),
            )
            pack_id = cur.lastrowid
            conn.executemany(
                "INSERT OR IGNORE INTO models (pack_id, relative_path, ext, size_bytes) VALUES (?, ?, ?, ?)",
                [(pack_id, relative_path, ext, size_bytes) for relative_path, ext, size_bytes in model_rows],
            )
    except sqlite3.IntegrityError as e:
        existing = find_pack_by_unit_id(conn, unit_id) or find_pack_by_stl_out_path(conn, stl_out_path)
        where = f" (already recorded at {existing['stl_out_path']!r})" if existing else ""
        raise PackConflictError(
            f"cannot adopt {stl_out_path!r}: a pack row already claims its unit_id or path{where}. "
            "If a library's root was moved, set it aside and give it its new path on the Libraries page, "
            "rather than re-adopting"
        ) from e
    return pack_id


def add_model(
    conn: sqlite3.Connection, pack_id: int, relative_path: str, ext: str, size_bytes: int
) -> None:
    """Adds one models row to an already-recorded pack. Used by
    execution/reconcile.py's re-sync for a file that appeared on disk
    after the pack was recorded."""
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO models (pack_id, relative_path, ext, size_bytes) VALUES (?, ?, ?, ?)",
            (pack_id, relative_path, ext, size_bytes),
        )


def delete_model(conn: sqlite3.Connection, pack_id: int, relative_path: str) -> None:
    """Removes one models row, for a file that no longer exists on disk.

    This is the ONLY place in reconcile's re-sync where a cascade fires:
    thumbnail_failures.model_id and user_marks.model_id are ON DELETE
    CASCADE, so this discards the recorded reason a model has no thumbnail
    and any favorite/wishlist mark on it - and the rendered thumbnail goes
    with them, by the explicit delete a cascade across an ATTACH cannot
    do. That is correct and unavoidable for a file that is genuinely gone
    - but it is exactly why reconcile diffs on relative_path and only
    calls this for a real disappearance, instead of rebuilding a pack's
    model rows wholesale."""
    with conn:
        rows = conn.execute(
            "SELECT id FROM models WHERE pack_id = ? AND relative_path = ?", (pack_id, relative_path)
        ).fetchall()
        _forget_model_images(conn, [row[0] for row in rows])
        conn.execute("DELETE FROM models WHERE pack_id = ? AND relative_path = ?", (pack_id, relative_path))


def model_file_changed(conn: sqlite3.Connection, pack_id: int, relative_path: str, size_bytes: int) -> None:
    """Records that a model's file changed on disk: its new size, and the
    pictures drawn from the old file let go.

    The thumbnail, any recorded failure, the verdict on the file (schema
    58) and its colours (schema 91) go, in the same transaction, so the
    next backfill renders, judges and reads the model again, and so does
    the check job's record of having passed it over (schema 61), so that
    once drawn again it is offered to Check them again; a changed file
    used to keep the thumbnail of the one it replaced for good, because
    the backfill asks only whether a thumbnail exists. `preview_owed` goes
    with the thumbnail it qualified. `preview_stale` (schema 50) tells
    that render to write over the full-size preview in `_img_`, which
    shows the old file too - unless the archive carried that preview in
    (preview_is_authors): the author's picture is kept, as everywhere.

    Never printed_status, printer_id, print_technology, orientation or a
    mark, which are a person's and have nothing to do with the file's
    bytes - which is why reconcile diffs rather than rebuilding a pack."""
    with conn:
        rows = conn.execute(
            "SELECT id FROM models WHERE pack_id = ? AND relative_path = ?", (pack_id, relative_path)
        ).fetchall()
        model_ids = [row[0] for row in rows]
        _forget_model_images(conn, model_ids)
        conn.executemany("DELETE FROM thumbnail_failures WHERE model_id = ?", [(i,) for i in model_ids])
        conn.executemany("DELETE FROM model_checks WHERE model_id = ?", [(i,) for i in model_ids])
        conn.executemany("DELETE FROM model_checks_passed WHERE model_id = ?", [(i,) for i in model_ids])
        # And what was read of its colours (schema 91), read again as the
        # thumbnails draw it.
        conn.executemany("DELETE FROM model_colours WHERE model_id = ?", [(i,) for i in model_ids])
        conn.executemany("DELETE FROM model_colour_readings WHERE model_id = ?", [(i,) for i in model_ids])
        conn.execute(
            "UPDATE models SET size_bytes = ?, preview_owed = 0, preview_stale = ? "
            "WHERE pack_id = ? AND relative_path = ?",
            (size_bytes, int(not preview_is_authors(conn, pack_id, relative_path)), pack_id, relative_path),
        )


def redraw_model(conn: sqlite3.Connection, model_id: int) -> bool:
    """Lets go of the pictures drawn of a model's file, so the next backfill
    draws it again, in the caller's transaction: the thumbnail, any recorded
    failure, and - as model_file_changed does, for the same reason - the
    full-size preview in `_img_`, which that render writes over unless the
    archive carried it in - or the file was found corrupted, which gets no
    preview and whose old one goes instead (execution/model_previews.py). The
    verdict on the file stays: the file has not changed (for a file drawn
    before the fixes that draw it whole). Whether it had a thumbnail to let
    go."""
    row = conn.execute("SELECT pack_id, relative_path FROM models WHERE id = ?", (model_id,)).fetchone()
    if row is None:
        return False
    pack_id, relative_path = row[0], row[1]
    had = conn.execute("DELETE FROM images.thumbnails WHERE model_id = ?", (model_id,)).rowcount > 0
    conn.execute("DELETE FROM thumbnail_failures WHERE model_id = ?", (model_id,))
    corrupted = conn.execute(
        "SELECT 1 FROM model_checks WHERE model_id = ? AND kind IS NOT NULL", (model_id,)
    ).fetchone()
    conn.execute(
        "UPDATE models SET preview_owed = 0, preview_stale = ? WHERE id = ?",
        (int(not corrupted and not preview_is_authors(conn, pack_id, relative_path)), model_id),
    )
    return had


def redraw_daz_models(conn: sqlite3.Connection, pack_id: int, changed: Iterable[str]) -> int:
    """Lets go of what was drawn, or failed to be, of each `.duf` in a
    pack whose picture is among the files that `changed` (daz_pictures).
    How many."""
    changed = [path for path in changed if path.lower().endswith(".png")]
    if not changed:
        return 0
    with conn:
        models = dict(
            conn.execute(
                "SELECT relative_path, id FROM models WHERE pack_id = ? AND ext = ?",
                (pack_id, daz_pictures.EXT.lstrip(".")),
            ).fetchall()
        )
        shown = daz_pictures.shown_by(changed, models)
        for relative_path in shown:
            redraw_model(conn, models[relative_path])
    return len(shown)


def set_pack_dest_manifest_hash(conn: sqlite3.Connection, pack_id: int, value: str | None) -> None:
    with conn:
        conn.execute("UPDATE packs SET dest_manifest_hash = ? WHERE id = ?", (value, pack_id))


def set_pack_display_name(conn: sqlite3.Connection, pack_id: int, value: str) -> None:
    """Only execution/reconcile.py calls this, to bring a row's name back
    in line with its folder. There is no WebUI rename yet; when there is,
    it renames the folder too, so this stays the one definition."""
    with conn:
        conn.execute("UPDATE packs SET display_name = ? WHERE id = ?", (value, pack_id))


def set_pack_accepted_at(conn: sqlite3.Connection, pack_id: int, value: str) -> None:
    """Only execution/cleanup.py calls this, and only for a pack whose
    folder mtime it just dragged back out of the future.

    accepted_at is deliberately captured once, at adoption, and never
    re-derived - execution/reconcile.py's _accepted_at_from_mtime says
    why, and a re-derive would scramble the library's chronology every
    time a thumbnail backfill touched a folder. So a row written from a
    mtime that was wrong stays wrong on its own, and correcting the disk
    without correcting the row would fix nothing anyone can see."""
    with conn:
        conn.execute("UPDATE packs SET accepted_at = ? WHERE id = ?", (value, pack_id))


def set_category_hidden(conn: sqlite3.Connection, name: str, *, hidden: bool) -> None:
    """Hide or show a category by NAME, so packs filed into it later
    inherit the decision. Hiding `Adult` and then processing another
    Adult pack must not put that pack in front of a child - which a bulk
    write over today's members could not prevent."""
    with conn:
        if hidden:
            conn.execute(
                "INSERT OR IGNORE INTO hidden_categories (name, hidden_at) VALUES (?, ?)", (name, _now_iso())
            )
        else:
            conn.execute("DELETE FROM hidden_categories WHERE name = ?", (name,))


def packs_by_library_in_category(conn: sqlite3.Connection, category: str) -> dict[int | None, int]:
    """library id -> its packs in the category, in any case; None for the
    packs in no library."""
    return dict(
        conn.execute(
            "SELECT folder_id, COUNT(*) FROM packs WHERE category = ? COLLATE NOCASE GROUP BY folder_id", (category,)
        ).fetchall()
    )


def packs_per_category(conn: sqlite3.Connection) -> dict[str, int]:
    """Every category a pack is in and its packs, under the one spelling
    the Categories page gives a name spelt in several ways."""
    return dict(
        conn.execute("SELECT MIN(category), COUNT(*) FROM packs GROUP BY category COLLATE NOCASE").fetchall()
    )


def packs_in_categories(conn: sqlite3.Connection, categories: Sequence[str]) -> list[sqlite3.Row]:
    """The id, category, library and path of every pack in any of the
    categories, whose names are compared in any case."""
    rows: list[sqlite3.Row] = []
    for chunk in _chunked(list(categories)):
        marks = ",".join("?" * len(chunk))
        rows += conn.execute(
            f"SELECT id, category, folder_id, stl_out_path FROM packs WHERE category COLLATE NOCASE IN ({marks})",
            chunk,
        )
    return rows


def pack_joins_category(
    conn: sqlite3.Connection,
    pack_id: int,
    *,
    category: str,
    stl_out_path: str,
    longer_name: str | None,
    was_in: str,
    tag: str | None,
    user_id: int | None,
) -> None:
    """The row half of one pack's move in a merge of categories, whose
    folder is at `stl_out_path` now: its category and the prints in it;
    its `longer_name`, if another pack there had its name; `tag`, its old
    category's name kept; and the category hidden if `was_in` was. In one
    transaction, so no reader finds a pack of a hidden category shown.

    The admin saw the longer name before it was given, so it is the one
    chosen for the pack, and the naming rules leave it alone
    (set_pack_name)."""
    with conn:
        old = _pack_path(conn, pack_id)
        conn.execute(
            "UPDATE packs SET category = ?1, stl_out_path = ?2, display_name = COALESCE(?3, display_name), "
            "chosen_name = COALESCE(?3, chosen_name) WHERE id = ?4",
            (category, stl_out_path, longer_name, pack_id),
        )
        handover.prints_follow(conn, old, stl_out_path)
        conn.execute(
            "INSERT OR IGNORE INTO hidden_categories (name, hidden_at) "
            "SELECT ?, hidden_at FROM hidden_categories WHERE name = ?",
            (category, was_in),
        )
        if tag is not None:
            tags.attach_tag(conn, [pack_id], tag, user_id=user_id)


def pack_names_below(conn: sqlite3.Connection, category_folder: str) -> set[str]:
    """The folder names of the packs recorded in one category's folder."""
    return set(packs_below(conn, category_folder))


def packs_below(conn: sqlite3.Connection, category_folder: str) -> dict[str, int]:
    """The packs recorded in one category's folder, by their folders' names."""
    return {
        row[0].rsplit("/", 1)[-1]: row[1]
        for row in conn.execute(
            "SELECT stl_out_path, id FROM packs WHERE stl_out_path >= ? AND stl_out_path < ?",
            (category_folder + "/", category_folder + "0"),
        )
    }


def rename_category(
    conn: sqlite3.Connection,
    folder_id: int,
    *,
    old: str,
    new: str,
    old_path: str,
    new_path: str,
    left: Sequence[str] = (),
) -> int:
    """The row half of a category's new name in one library, once its
    folder is at `new_path`: every pack below `old_path`, the prints
    recorded there and the category's hidden mark, in one transaction, so
    no reader finds a pack of a hidden category shown, or in two places.
    `left` are the pack folders still at `old_path`, whose rows stay.
    Returns how many packs follow.

    A pack recorded at `new_path` already, whose folder is gone, raises
    IntegrityError (stl_out_path is UNIQUE), and the caller puts the
    folder back."""
    with conn:
        packs = conn.execute(
            # A range on the path's index, not LIKE: a name can hold `_`
            # or `%`.
            "UPDATE packs SET category = ?, stl_out_path = ? || substr(stl_out_path, ?) "
            "WHERE folder_id = ? AND stl_out_path >= ? AND stl_out_path < ?",
            (new, new_path, len(old_path) + 1, folder_id, old_path + "/", old_path + "0"),
        ).rowcount
        handover.prints_follow(conn, old_path, new_path)
        for name in left:
            was, now = f"{new_path}/{name}", f"{old_path}/{name}"
            packs -= conn.execute(
                "UPDATE packs SET category = ?, stl_out_path = ? WHERE stl_out_path = ?", (old, now, was)
            ).rowcount
            handover.prints_follow(conn, was, now)
        _hidden_follows(conn, old, new)
    return packs


def hidden_category_follows(conn: sqlite3.Connection, old: str, new: str) -> None:
    """A renamed category's hidden mark, for one no library has a pack in."""
    with conn:
        _hidden_follows(conn, old, new)


def _hidden_follows(conn: sqlite3.Connection, old: str, new: str) -> None:
    """`new` is hidden if `old` was. `old` keeps its mark while a pack is
    left in it, in a library that could not be written. The name is
    compared in any case, so a category given other letter case has the
    one mark, respelled."""
    conn.execute(
        "INSERT OR REPLACE INTO hidden_categories (name, hidden_at) "
        "SELECT ?, hidden_at FROM hidden_categories WHERE name = ?",
        (new, old),
    )
    conn.execute(
        "DELETE FROM hidden_categories WHERE name = ?1 AND ?1 <> ?2 COLLATE NOCASE "
        "AND NOT EXISTS (SELECT 1 FROM packs WHERE category = ?1 COLLATE NOCASE)",
        (old, new),
    )


def list_hidden_categories(conn: sqlite3.Connection) -> list[str]:
    return [row[0] for row in conn.execute("SELECT name FROM hidden_categories ORDER BY name COLLATE NOCASE")]


def get_visible_pack(conn: sqlite3.Connection, pack_id: int, *, include_hidden: bool) -> sqlite3.Row | None:
    """get_pack, plus the visibility rule. `include_hidden` is the
    caller's answer to "is this an admin?", passed rather than looked up
    here so the decision is visible at every call site."""
    if include_hidden:
        return get_pack(conn, pack_id)
    return conn.execute(
        f"SELECT * FROM packs p WHERE p.id = ? AND {visible_to_viewers_sql()}", (pack_id,)
    ).fetchone()


def get_visible_pack_for_model(
    conn: sqlite3.Connection, model_id: int, *, include_hidden: bool
) -> sqlite3.Row | None:
    """The pack a model belongs to, if the caller may see it.

    Model-level routes - a thumbnail, a full-size preview, a single-file
    download - are the ones where the pack id is not in the URL at all,
    so the join has to happen here rather than being remembered at each
    of them.
    """
    clause = "" if include_hidden else f" AND {visible_to_viewers_sql()}"
    return conn.execute(
        f"SELECT p.* FROM packs p JOIN models m ON m.pack_id = p.id WHERE m.id = ?{clause}", (model_id,)
    ).fetchone()


def set_pack_category(conn: sqlite3.Connection, pack_id: int, category: str, stl_out_path: str) -> None:
    """The row half of a recategorization, and it is deliberately ONE
    statement with the path in it.

    `packs.category` is a read model of `stl_out_path` (see "Schema &
    what writes to it"), so an interface that let a caller set one
    without the other would be an interface for making them disagree.
    `stl_out_path` is UNIQUE, so a destination another pack already
    claims raises IntegrityError here rather than being written - which
    is what lets execution/recategorize.py put the folder back. A print
    recorded inside the folder follows it. A pack that leaves a hidden
    category for one that is shown stays hidden, by a mark of its own.
    """
    with conn:
        old = _pack_path(conn, pack_id)
        conn.execute(
            "UPDATE packs SET category = ?, stl_out_path = ?, hidden = ? WHERE id = ?",
            (category, stl_out_path, int(handover.hidden_from(conn, [pack_id], category)), pack_id),
        )
        handover.prints_follow(conn, old, stl_out_path)


#: What a rename does to a pack's original name (schema 48): a rename by hand
#: leaves it as it is; the import's renaming records the name it renamed from,
#: keeping one already there; Revert, which puts that name back, clears it.
ORIGINAL_KEPT, ORIGINAL_RECORDED, ORIGINAL_CLEARED = "kept", "recorded", "cleared"

_ORIGINAL_SET = {
    ORIGINAL_KEPT: "",
    # The right-hand sides read the row as it was: display_name here is
    # the name being renamed from.
    ORIGINAL_RECORDED: "original_name = COALESCE(original_name, display_name), ",
    ORIGINAL_CLEARED: "original_name = NULL, ",
}


def set_pack_name(
    conn: sqlite3.Connection,
    pack_id: int,
    display_name: str,
    stl_out_path: str,
    *,
    original: str = ORIGINAL_KEPT,
    marketing_version: int | None = None,
    chosen: bool = False,
    change: import_changes.Change | None = None,
) -> None:
    """The row half of a rename, and one statement for the same reason
    set_pack_category is: `display_name` is the pack FOLDER's name (see
    record_accepted_unit), so an interface that let a caller set the name
    without the path would be an interface for making the two disagree -
    which is the bug that correction was written to close.

    `stl_out_path` is UNIQUE, so a name another pack in the same category
    already holds raises IntegrityError here rather than being written,
    which is what lets execution/renaming.py put the folder back.

    `original` says what becomes of the name the pack had before the tool renamed it
    (ORIGINAL_*), in the same statement, so a renamed pack can never be found without it.
    `marketing_version` stamps the creator-tag list a renaming applied
    (`packs.marketing_strings_db_version`, a record only: nothing reads it yet). `chosen`
    records the new name as the one a person chose (`packs.chosen_name`, schema 49): a
    rename by hand and a Revert are, and the naming rules never rename such a pack again.
    A print recorded inside the folder follows it. `change` is the line of an adding's
    list of changes, written with it.
    """
    stamp = "marketing_strings_db_version = ?, " if marketing_version is not None else ""
    params: tuple = (marketing_version,) if marketing_version is not None else ()
    if chosen:
        stamp += "chosen_name = ?, "
        params += (display_name,)
    with conn:
        old = _pack_path(conn, pack_id)
        conn.execute(
            f"UPDATE packs SET {_ORIGINAL_SET[original]}{stamp}display_name = ?, stl_out_path = ? WHERE id = ?",
            (*params, display_name, stl_out_path, pack_id),
        )
        handover.prints_follow(conn, old, stl_out_path)
        if change is not None:
            import_changes.note(conn, change, pack_id)


def _pack_path(conn: sqlite3.Connection, pack_id: int) -> str | None:
    row = conn.execute("SELECT stl_out_path FROM packs WHERE id = ?", (pack_id,)).fetchone()
    return None if row is None else row[0]


def choose_pack_name(conn: sqlite3.Connection, pack_id: int, name: str | None) -> None:
    """The name a person chose for a pack's folder on the list of pack
    renames, or None to leave it to the naming rules again. Nothing moves: the
    renaming does."""
    with conn:
        conn.execute("UPDATE packs SET chosen_name = ? WHERE id = ?", (name, pack_id))


def renamed_pack_count(conn: sqlite3.Connection, folder_id: int) -> int:
    """How many of a library's packs carry the name they had before the
    tool renamed them (schema 48)."""
    return conn.execute(
        "SELECT COUNT(*) FROM packs WHERE folder_id = ? AND original_name IS NOT NULL", (folder_id,)
    ).fetchone()[0]


def carry_pack(conn: sqlite3.Connection, pack_id: int, stl_out_path: str, *, adopted_unit_id: str) -> int:
    """A pack folder moved or renamed outside the tool, its row carried to where
    the folder is now, in one transaction: its path, with the category, display
    name and library read from it as every writer of a row reads them, and the
    path of every print job recorded inside its old folder, as
    repoint_library_folder rewrites a library's. Everything else keys on the
    pack's id or is relative to its folder, so nothing else moves.

    An adopted row's unit_id is derived from its path, and takes the one
    its new path derives, `adopted_unit_id`: kept, the old path's id would
    refuse a pack adopted at that path later. Not when another row holds
    it already - a pack renamed by the tool keeps its id - nor for a row a
    run or a merge recorded, whose id is not a path's.

    `stl_out_path` is UNIQUE, so a path another row took meanwhile raises
    IntegrityError, with nothing written. Returns how many print jobs followed
    it. A row an earlier reading found gone is gone no more (missing_since).

    A folder renamed outside the tool was renamed by a person, so its new name is
    the one chosen for it (`chosen_name`): the naming rules leave it alone from
    then on. One only moved to another category keeps whatever it had.

    One carried out of a hidden category stays hidden, by a mark of its own,
    until the reading knows whether its whole category was renamed
    (hide_renamed_categories)."""
    with conn:
        return carry_row(conn, pack_id, stl_out_path, adopted_unit_id=adopted_unit_id)


def carry_row(conn: sqlite3.Connection, pack_id: int, stl_out_path: str, *, adopted_unit_id: str) -> int:
    """carry_pack, in a transaction of the caller's: a pack moved to
    another library is recorded with the step of its move
    (pack_moves.pack_has_moved)."""
    old = _pack_path(conn, pack_id)
    category = category_of_pack_path(stl_out_path)
    conn.execute(
        f"""
        UPDATE packs SET stl_out_path = ?, display_name = ?, category = ?,
            chosen_name = CASE WHEN display_name != ? THEN ? ELSE chosen_name END,
            folder_id = {folder_of_path_sql("?")}, missing_since = NULL, hidden = ?,
            unit_id = CASE WHEN kind = 'adopted' AND NOT EXISTS (SELECT 1 FROM packs WHERE unit_id = ?)
                THEN ? ELSE unit_id END
        WHERE id = ?
        """,
        (
            stl_out_path,
            Path(stl_out_path).name,
            category,
            Path(stl_out_path).name,
            Path(stl_out_path).name,
            stl_out_path,
            int(handover.hidden_from(conn, [pack_id], category)),
            adopted_unit_id,
            adopted_unit_id,
            pack_id,
        ),
    )
    return handover.prints_follow(conn, old, stl_out_path)


def hide_renamed_categories(conn: sqlite3.Connection, left: Sequence[tuple[int, str, str]]) -> list[str]:
    """Once a reading has carried its packs: each category whose every
    pack came out of one hidden category, which is that category's folder
    renamed whole outside the tool, or a copy of the database restored
    from before its rename, is hidden as a rename would have left it, and
    its packs give back the marks they were carried with. `left` is each
    pack carried with such a mark, the category it left and the one it is
    in. Returns the categories hidden.

    Any other keeps its packs hidden one by one: one pack moved by hand
    into *Fantasy* does not hide the rest of it. Nor does `_UNSORTED`
    become hidden, where every later import without a category goes."""
    came: dict[str, list[tuple[int, str, str]]] = {}
    for one in left:
        came.setdefault(category_key(one[2]), []).append(one)
    hidden = []
    with conn:
        for packs in came.values():
            _id, old, new = packs[0]
            there = conn.execute("SELECT COUNT(*) FROM packs WHERE category = ? COLLATE NOCASE", (new,)).fetchone()[0]
            if is_unsorted(new) or there != len(packs) or len({category_key(was) for _id, was, _now in packs}) > 1:
                continue
            _hidden_follows(conn, old, new)
            conn.executemany("UPDATE packs SET hidden = 0 WHERE id = ?", [(pack_id,) for pack_id, _was, _now in packs])
            hidden.append(new)
    return hidden


def record_missing_packs(conn: sqlite3.Connection, gone: Sequence[int], found: Sequence[int]) -> None:
    """What a reading's missing check saw, in one transaction: the packs in
    `gone` found absent - marked from now, unless an earlier reading marked
    them already - and the packs in `found` there again, unmarked. A pack the
    check could not look at is in neither, and keeps what it had."""
    now = _now_iso()
    with conn:
        for chunk in _chunked(list(gone)):
            conn.execute(
                f"UPDATE packs SET missing_since = ? WHERE missing_since IS NULL "
                f"AND id IN ({','.join('?' * len(chunk))})",
                (now, *chunk),
            )
        for chunk in _chunked(list(found)):
            conn.execute(
                f"UPDATE packs SET missing_since = NULL WHERE id IN ({','.join('?' * len(chunk))})", tuple(chunk)
            )


def model_file_totals(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every pack with models: its path, its library, how many model files
    it has and their bytes - the pair a pack moved by hand is first looked
    for by. One pass over models' pack_id index, 0.1 s at 752,838 models."""
    return conn.execute(
        "SELECT p.id, p.stl_out_path, p.folder_id, COUNT(*) AS model_count, SUM(m.size_bytes) AS model_bytes "
        "FROM packs p JOIN models m ON m.pack_id = p.id GROUP BY p.id"
    ).fetchall()


def move_models(conn: sqlite3.Connection, pack_id: int, moves: Sequence[tuple[str, str]]) -> None:
    """Model files moved inside their pack, (old path, new path) each: the
    rows' paths rewritten in one transaction, so each keeps its id - its
    thumbnail, marks, printed status, printer and orientation. The search
    index follows by its update trigger. The caller has made sure no row holds
    a new path."""
    with conn:
        conn.executemany(
            "UPDATE models SET relative_path = ? WHERE pack_id = ? AND relative_path = ?",
            [(new, pack_id, old) for old, new in moves],
        )


#: Every column that names a path inside a pack, (table, column), each
#: table with a pack_id: what rename_in_pack rewrites. A print job's path
#: is absolute and keyed by no pack: handover.prints_follow rewrites it.
PACK_PATH_COLUMNS = (
    ("models", "relative_path"),
    ("pack_files", "relative_path"),
    ("pack_covers", "relative_path"),
    ("pack_covers", "video_path"),
    ("pack_original_images", "relative_path"),
    ("pack_missing_files", "relative_path"),
)


def rename_in_pack(conn: sqlite3.Connection, pack_id: int, old: str, new: str) -> None:
    """A folder or file inside a pack renamed from `old` to `new`, paths
    inside the pack: every row that names it, or a path below it,
    rewritten in one transaction. A model keeps its id, and so its
    thumbnail, marks, printed state and orientation; the content index's
    rows move, so what was read is not read again; and a cover follows
    its image, and a print recorded there its file. The search index
    follows by its trigger. A model given another model format's
    extension keeps its thumbnail too, drawn from the same bytes, and
    its `ext` follows. The caller has made sure no row holds a path
    `new` would give.

    Compared with substr, not LIKE: a name holding `_` or `%` would be a
    pattern."""
    below = old + "/"
    with conn:
        for table, column in PACK_PATH_COLUMNS:
            conn.execute(
                f"UPDATE {table} SET {column} = ? || substr({column}, ?) "
                f"WHERE pack_id = ? AND ({column} = ? OR substr({column}, 1, ?) = ?)",
                (new, len(old) + 1, pack_id, old, len(below), below),
            )
        # A file given another extension asks its bytes another question:
        # what they say against its name is unknown until read again
        # (schema 56, pack_files.content_ext). A folder's rename and a
        # file's under the same extension keep it.
        if _extension(old) != _extension(new):
            conn.execute(
                "UPDATE pack_files SET content_ext = NULL WHERE pack_id = ? AND relative_path = ?", (pack_id, new)
            )
            # A model renamed as another model format, an STL named
            # `.3mf`, is another reader's from now on: what the old one
            # said of it, a thumbnail it could not draw, a file it called
            # corrupted, is forgotten for the next pass to ask again.
            if _extension(new) in MODEL_EXTS:
                conn.execute(
                    "UPDATE models SET ext = ? WHERE pack_id = ? AND relative_path = ?",
                    (_extension(new), pack_id, new),
                )
                for table in (
                    "thumbnail_failures",
                    "model_checks",
                    "model_checks_passed",
                    "model_colours",
                    "model_colour_readings",
                ):
                    conn.execute(
                        f"DELETE FROM {table} WHERE model_id IN "
                        "(SELECT id FROM models WHERE pack_id = ? AND relative_path = ?)",
                        (pack_id, new),
                    )
        pack_path = _pack_path(conn, pack_id)
        if pack_path is not None:
            handover.prints_follow(conn, f"{pack_path}/{old}", f"{pack_path}/{new}")
        # A rename changes no size; re-summed all the same, so that every
        # writer of pack_files keeps the size (keep_pack_size).
        keep_pack_size(conn, pack_id)


def _extension(relative_path: str) -> str:
    name = relative_path.rsplit("/", 1)[-1]
    return name.rsplit(".", 1)[1].lower() if "." in name else ""


def _below(folder: str) -> tuple[str, str]:
    """The two bounds every path below `folder` sorts between: `folder/`
    and `folder0`, `0` being the character after `/`. A range the
    (pack_id, relative_path) index answers, where substr would read each
    of the pack's rows."""
    return folder + "/", folder + "0"


def move_up_in_pack(
    conn: sqlite3.Connection,
    pack_id: int,
    subfolder: str,
    folder: str,
    *,
    renamed: dict[str, str] | None = None,
    copies: Iterable[str] = (),
    copies_at: str | None = None,
) -> None:
    """Everything in `subfolder` moved up into `folder`, paths inside the
    pack and `folder` "" for the pack's own: every row that names a path
    below the subfolder rewritten in one transaction, as rename_in_pack
    does, so a model keeps its id. `renamed` maps an item that came up
    under another name to that name. `copies` are items that did not move
    - copies about to be deleted - whose rows stay, under `copies_at` when
    the subfolder stepped aside under that name first. The caller has made
    sure no row holds a path the move gives. A print recorded below the
    subfolder moves up with its file; a copy is a picture
    (execution/folder_compaction.py), which no print job is.

    A subfolder holding an item of its own name - `Wolf Vest/Wolf Vest/` -
    gives that item's rows paths the subfolder's other rows hold until
    they move: `Wolf Vest/Wolf Vest/forarm left.stl` comes up as `Wolf
    Vest/forarm left.stl` while that row is still there, and SQLite checks
    each row's UNIQUE as it goes, so the rename was refused part way
    through, where at its end no two rows share a path - and a print job,
    whose path gives way to the one arriving, would have been replaced.
    That item's rows wait under a path no row holds while the rest come
    up, and follow last: a path inside a pack never starts with `/`, and a
    print job's always does."""
    start, end = _below(subfolder)
    up = folder + "/" if folder else ""
    staying = [start + name for name in copies]
    keep_out = f" AND {{column}} NOT IN ({', '.join('?' * len(staying))})" if staying else ""
    own = start + PurePosixPath(subfolder).name
    waiting, waiting_end = _below("/" + own)
    with conn:
        for table, column in PACK_PATH_COLUMNS:
            for name, new in (renamed or {}).items():
                conn.execute(
                    f"UPDATE {table} SET {column} = ? WHERE pack_id = ? AND {column} = ?",
                    (start + new, pack_id, start + name),
                )
            own_start, own_end = _below(own)
            conn.execute(
                f"UPDATE {table} SET {column} = '/' || {column} "
                f"WHERE pack_id = ? AND {column} >= ? AND {column} < ?",
                (pack_id, own_start, own_end),
            )
            conn.execute(
                f"UPDATE {table} SET {column} = ? || substr({column}, ?) "
                f"WHERE pack_id = ? AND {column} >= ? AND {column} < ?" + keep_out.format(column=column),
                (up, len(start) + 1, pack_id, start, end, *staying),
            )
            conn.execute(
                f"UPDATE {table} SET {column} = ? || substr({column}, ?) "
                f"WHERE pack_id = ? AND {column} >= ? AND {column} < ?",
                (up, len(start) + 2, pack_id, waiting, waiting_end),
            )
            if staying and copies_at is not None:
                conn.execute(
                    f"UPDATE {table} SET {column} = ? || substr({column}, ?) "
                    f"WHERE pack_id = ? AND {column} IN ({', '.join('?' * len(staying))})",
                    (copies_at + "/", len(start) + 1, pack_id, *staying),
                )
        pack_path = _pack_path(conn, pack_id)
        if pack_path is not None:
            for name, new in (renamed or {}).items():
                handover.prints_follow(conn, f"{pack_path}/{start}{name}", f"{pack_path}/{start}{new}")
            handover.prints_follow(conn, f"{pack_path}/{own}", f"compacting:{pack_path}/{own}")
            handover.prints_follow(conn, f"{pack_path}/{subfolder}", f"{pack_path}/{folder}" if folder else pack_path)
            handover.prints_follow(
                conn, f"compacting:{pack_path}/{own}", f"{pack_path}/{up}{PurePosixPath(subfolder).name}"
            )
        keep_pack_size(conn, pack_id)


def forget_copy_in_pack(conn: sqlite3.Connection, pack_id: int, copy: str, kept: str) -> None:
    """A file deleted from a pack because `kept` beside it is the same:
    its rows go, and a cover made from it is now made from `kept`."""
    with conn:
        conn.execute("DELETE FROM pack_files WHERE pack_id = ? AND relative_path = ?", (pack_id, copy))
        for table in ("pack_original_images", "pack_missing_files"):
            conn.execute(f"DELETE FROM {table} WHERE pack_id = ? AND relative_path = ?", (pack_id, copy))
        for column in ("relative_path", "video_path"):
            conn.execute(
                f"UPDATE pack_covers SET {column} = ? WHERE pack_id = ? AND {column} = ?", (kept, pack_id, copy)
            )
        keep_pack_size(conn, pack_id)


def paths_held_in_pack(
    conn: sqlite3.Connection, pack_id: int, paths: Iterable[str], *, apart_from: str | None = None
) -> list[str]:
    """Which of `paths` - inside the pack - a model or an indexed file is
    at, or below: names a move must not land on. Rows below `apart_from`
    are not counted: they are the folder being moved."""
    held = []
    apart = _below(apart_from) if apart_from is not None else None
    for path in paths:
        start, end = _below(path)
        for table in ("models", "pack_files"):
            query = (
                f"SELECT relative_path FROM {table} WHERE pack_id = ? "
                f"AND (relative_path = ? OR (relative_path >= ? AND relative_path < ?))"
            )
            args: list = [pack_id, path, start, end]
            if apart is not None:
                query += " AND NOT (relative_path >= ? AND relative_path < ?)"
                args += list(apart)
            if conn.execute(query + " LIMIT 1", args).fetchone() is not None:
                held.append(path)
                break
    return held


def model_folder_totals(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every top-level folder of a pack that holds models: the pack, its
    path and library, the folder's name, how many model files it holds and
    their bytes - the pair a folder moved out of a pack by hand is first
    looked for by. One pass over `models`, 0.55 s at 766,962 models and
    30,228 folders."""
    return conn.execute(
        "SELECT p.id, p.stl_out_path, p.folder_id, f.folder, f.model_count, f.model_bytes FROM ("
        "SELECT pack_id, substr(relative_path, 1, instr(relative_path, '/') - 1) AS folder, "
        "COUNT(*) AS model_count, SUM(size_bytes) AS model_bytes "
        "FROM models WHERE instr(relative_path, '/') > 0 GROUP BY pack_id, folder"
        ") f JOIN packs p ON p.id = f.pack_id"
    ).fetchall()


def folder_model_files(conn: sqlite3.Connection, pack_id: int, folder: str) -> frozenset[tuple[str, int]]:
    """The model files under a pack's `folder`, at any depth, as (path
    inside the folder, size): as pack_model_files gives a whole pack's."""
    start, end = _below(folder)
    strip = len(start)
    return frozenset(
        (row[0][strip:], row[1])
        for row in conn.execute(
            "SELECT relative_path, size_bytes FROM models WHERE pack_id = ? AND relative_path >= ? "
            "AND relative_path < ?",
            (pack_id, start, end),
        )
    )


def model_paths_ending(conn: sqlite3.Connection, size: int, tail: str) -> list[tuple[int, str]]:
    """(pack id, path in the pack) of every model file of `size` bytes whose
    path ends `/tail`: where a folder holding that file at `tail` may have
    been, at any depth. The content index answers by size, on its
    (size_bytes, crc32) index; a model row with no index row is asked by
    itself - a pack no pass has indexed, or a row kept under a folder gone
    from its pack by a reading of that one pack, whose index forgot the
    file: exactly where a folder moved by hand waits to be found."""
    end = "/" + tail
    rows = conn.execute(
        "SELECT f.pack_id, f.relative_path FROM pack_files f "
        "JOIN models m ON m.pack_id = f.pack_id AND m.relative_path = f.relative_path WHERE f.size_bytes = ? "
        "UNION SELECT m.pack_id, m.relative_path FROM models m "
        "LEFT JOIN pack_files f ON f.pack_id = m.pack_id AND f.relative_path = m.relative_path "
        "WHERE f.pack_id IS NULL AND m.size_bytes = ?",
        (size, size),
    )
    return [(pack_id, path) for pack_id, path in rows if path.endswith(end)]


def pack_model_files(conn: sqlite3.Connection, pack_id: int) -> frozenset[tuple[str, int]]:
    """A pack's model files as (path inside the pack, size): what a pack
    moved by hand is recognised by. Nothing else of the pack is in it -
    its `_img_` previews and every other file are not models."""
    return frozenset(
        (row[0], row[1])
        for row in conn.execute("SELECT relative_path, size_bytes FROM models WHERE pack_id = ?", (pack_id,))
    )


def list_categories(conn: sqlite3.Connection) -> list[str]:
    """Every main category with at least one pack in it, in the order a
    person would look for them.

    Off the database rather than off the filesystem, which is what
    execution/merge.py used to do because the column did not exist yet.
    A directory listing over NFS to answer a question one indexed column
    can answer is a walk for nothing - and it also reported category
    folders that hold no packs at all, which is an option that narrows
    to an empty page.
    """
    return [
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT category FROM packs WHERE category IS NOT NULL AND category <> '' "
            "ORDER BY category COLLATE NOCASE"
        )
    ]


def set_pack_print_technology(conn: sqlite3.Connection, pack_id: int, value: str | None) -> None:
    with conn:
        conn.execute("UPDATE packs SET print_technology = ? WHERE id = ?", (value, pack_id))


def set_packs_print_technology(conn: sqlite3.Connection, pack_ids: Iterable[int], value: str | None) -> int:
    """Give every pack in `pack_ids` the print technology `value` - the
    dock's Change technology... - in one statement and one transaction,
    and return how many rows it set. A model's own technology is left
    alone: it still wins for that model."""
    ids = sorted(set(pack_ids))
    if not ids:
        return 0
    if value not in (None, "resin", "fdm", "both"):
        raise ValueError(f"not a print technology: {value!r}")
    # The ids as a temp table, as the selection's other reads take them:
    # a selection can be thousands long. One transaction for the lot.
    with _picked_packs(conn, ids):
        return conn.execute(
            "UPDATE packs SET print_technology = ? WHERE id IN picked_packs", (value,)
        ).rowcount


def set_model_print_technology(conn: sqlite3.Connection, model_id: int, value: str | None) -> None:
    with conn:
        conn.execute("UPDATE models SET print_technology = ? WHERE id = ?", (value, model_id))


def set_model_orientation(conn: sqlite3.Connection, model_id: int, code: str | None) -> None:
    """The per-model orientation correction, as a signed-permutation matrix
    code or NULL for identity. The caller
    (webui/routes_library.set_model_orientation) has already validated the code
    with orientation.is_valid and reduced identity to None, so this only writes
    it."""
    with conn:
        conn.execute("UPDATE models SET orientation = ? WHERE id = ?", (code, model_id))


def set_model_printed_status(
    conn: sqlite3.Connection, model_id: int, status: str, printer_id: int | None = None
) -> None:
    with conn:
        if printer_id is None:
            conn.execute("UPDATE models SET printed_status = ? WHERE id = ?", (status, model_id))
        else:
            conn.execute(
                "UPDATE models SET printed_status = ?, printer_id = ? WHERE id = ?",
                (status, printer_id, model_id),
            )


def set_model_printer(conn: sqlite3.Connection, model_id: int, printer_id: int | None) -> None:
    """The printer alone, leaving printed_status untouched (the pack
    page's controls save themselves one field at a time). None means "no
    printer linked"."""
    with conn:
        conn.execute("UPDATE models SET printer_id = ? WHERE id = ?", (printer_id, model_id))


def sample_pack_folders(
    conn: sqlite3.Connection, *, include_hidden: bool, limit: int, folder_id: int | None = None
) -> list[str]:
    """A few pack folders the caller may see, for the client helper to
    check a library folder against (architecture.md, "The helper") - in
    the library `folder_id`, or in any.

    Random rather than the first few, so a helper does not decide the
    whole library is missing because one old pack was moved by hand, and
    never a pack whose folder a reading found gone, for an admin either:
    no computer finds it. The caller turns each path into segments
    relative to that library's root, and drops anything that does not lie
    under it.
    """
    terms, params = ["p.missing_since IS NULL"], []
    if not include_hidden:
        terms.append(visible_to_viewers_sql())
    if folder_id is not None:
        terms.append("p.folder_id = ?")
        params.append(folder_id)
    rows = conn.execute(
        f"SELECT p.stl_out_path FROM packs p WHERE {' AND '.join(terms)} ORDER BY RANDOM() LIMIT ?",
        (*params, max(0, limit)),
    ).fetchall()
    return [row["stl_out_path"] for row in rows]


def pack_folders_of_library(conn: sqlite3.Connection, folder_id: int) -> list[sqlite3.Row]:
    """Every pack of the library `folder_id` whose folder is there: its
    id, category, path and the name chosen for it, for working out its renames
    (planning/pack_renames.py). A pack a reading found gone from the
    share (`missing_since`) is left out - there is no folder to rename."""
    return conn.execute(
        "SELECT id, category, stl_out_path, chosen_name FROM packs"
        " WHERE folder_id = ? AND missing_since IS NULL ORDER BY category, stl_out_path",
        (folder_id,),
    ).fetchall()


def list_packs(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM packs ORDER BY accepted_at").fetchall()


def find_pack_by_source_hash(conn: sqlite3.Connection, source_hash: str) -> sqlite3.Row | None:
    """Used by planning/library_match.py to tell whether a candidate
    unit's content already exists anywhere in the library, regardless of
    where either one lives on disk - read-only, called from a real run's
    own internal dry-run pass as well as a standalone dry run (see
    architecture.md's "Content signatures" section)."""
    return conn.execute(
        "SELECT id, display_name, stl_out_path, accepted_at FROM packs WHERE source_hash = ?",
        (source_hash,),
    ).fetchone()


def find_pack_by_unit_id(conn: sqlite3.Connection, unit_id: str) -> sqlite3.Row | None:
    """The row holding this id, the identity column of `packs`. Not "the
    pack this download became": a later download of the same name has the
    same unit_id, and a pack made from it holds another
    (`second_unit_id`). Ask find_pack_a_run_made for that."""
    return conn.execute("SELECT * FROM packs WHERE unit_id = ?", (unit_id,)).fetchone()


def find_pack_a_run_made(conn: sqlite3.Connection, run_id: str, unit_id: str) -> sqlite3.Row | None:
    """The pack run `run_id` made from unit `unit_id`, wherever its folder
    is now, or None: no row yet, or a unit whose files went into a pack
    that was there already. What execution/cut_off_run.py takes a row back
    by, and the run is half of the question: asked by unit_id alone, it
    found the pack an earlier download of the same name had made, and
    deleted that."""
    return conn.execute(
        "SELECT * FROM packs WHERE run_id = ? AND unit_id IN (?, ?)",
        (run_id, unit_id, second_unit_id(unit_id, run_id)),
    ).fetchone()


def get_cached_source_hash(conn: sqlite3.Connection, unit_id: str, fingerprint: str) -> str | None:
    """planning/library_match.py's own cache lookup, keyed on both
    unit_id and the caller's freshly-computed (path, size, mtime_ns)
    fingerprint - a fingerprint mismatch (the file changed since it was
    last hashed) is treated as a cache miss, same as no row at all."""
    row = conn.execute(
        "SELECT source_hash FROM source_hash_cache WHERE unit_id = ? AND fingerprint = ?",
        (unit_id, fingerprint),
    ).fetchone()
    return row["source_hash"] if row else None


def upsert_source_hash_cache(conn: sqlite3.Connection, unit_id: str, fingerprint: str, source_hash: str) -> None:
    """Only ever called on a hash cache MISS (no row yet, or an existing
    row's fingerprint no longer matches - the caller already checked via
    get_cached_source_hash). exact_extracted_bytes is reset to NULL
    unconditionally here - a fresh row has nothing cached yet, and a
    changed fingerprint means any previously-cached extracted size was
    computed for different content, no longer valid for this one (see
    this table's own comment)."""
    with conn:
        conn.execute(
            """
            INSERT INTO source_hash_cache (unit_id, fingerprint, source_hash, computed_at, exact_extracted_bytes)
            VALUES (?, ?, ?, ?, NULL)
            ON CONFLICT(unit_id) DO UPDATE SET
                fingerprint = excluded.fingerprint,
                source_hash = excluded.source_hash,
                computed_at = excluded.computed_at,
                exact_extracted_bytes = NULL
            """,
            (unit_id, fingerprint, source_hash, _now_iso()),
        )


def prune_source_hash_cache(conn: sqlite3.Connection, live_unit_ids: Iterable[str]) -> int:
    """Drop cache rows for units that are no longer in `stl_dl`, and
    return how many went.

    The cache is keyed by unit_id and nothing ever removed a row, so a
    year of processed-and-deleted archives leaves a row each - 301 of
    them here, against 262 packs in the library. Harmless, and exactly
    the kind of harmless that is 20,000 rows at target scale.

    The CALLER decides when this is safe, and the rule is not obvious:
    only a complete, uncancelled scan knows the real live set. See
    planning/dryrun.py, where all three conditions are checked together.
    """
    removed = _delete_units_not_in(conn, "source_hash_cache", live_unit_ids)
    if removed:
        logger.info("pruned %d source hash cache row(s) for units no longer in stl_dl", removed)
    return removed


def get_cached_exact_extracted_bytes(conn: sqlite3.Connection, unit_id: str, fingerprint: str) -> int | None:
    """planning/freespace.py's own cache lookup, same (unit_id,
    fingerprint) keying as get_cached_source_hash - a fingerprint
    mismatch is a cache miss, same contract. Also returns None (not yet
    cached) when the row exists but exact_extracted_bytes is still NULL
    - either the exact computation was never attempted, or it was
    attempted and failed (corrupt/unlistable archive, too-deeply-nested,
    a nested entry over the size cap) - in both cases the caller must
    fall back to computing/guessing normally, exactly as if there were
    no row at all."""
    row = conn.execute(
        "SELECT exact_extracted_bytes FROM source_hash_cache WHERE unit_id = ? AND fingerprint = ?",
        (unit_id, fingerprint),
    ).fetchone()
    return row["exact_extracted_bytes"] if row and row["exact_extracted_bytes"] is not None else None


def upsert_cached_exact_extracted_bytes(
    conn: sqlite3.Connection, unit_id: str, fingerprint: str, exact_extracted_bytes: int
) -> None:
    """UPDATE-only, deliberately never INSERTs a fresh row: source_hash
    is NOT NULL on this table, so a row can only ever be created by
    upsert_source_hash_cache (which always runs first in
    planning/dryrun.py's per-unit flow, when a db connection exists at
    all - see freespace.py's own correction). The WHERE clause matching
    on fingerprint too (not just unit_id) means this is always a safe
    no-op if the row's fingerprint has since moved on for any reason -
    never writes a value against the wrong content snapshot."""
    with conn:
        conn.execute(
            "UPDATE source_hash_cache SET exact_extracted_bytes = ? WHERE unit_id = ? AND fingerprint = ?",
            (exact_extracted_bytes, unit_id, fingerprint),
        )


def list_models(conn: sqlite3.Connection, pack_id: int) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM models WHERE pack_id = ? ORDER BY relative_path", (pack_id,)).fetchall()


def list_pack_models_by_id(conn: sqlite3.Connection, pack_id: int, model_ids: Sequence[int]) -> list[sqlite3.Row]:
    """The models among `model_ids` that belong to this pack, in path
    order - a selection ticked on the pack page (webui/model_selection.py).
    An id from another pack, or one that names nothing any more, is simply
    absent; what that means is the caller's to say."""
    if not model_ids:
        return []
    marks = ", ".join("?" * len(model_ids))
    return conn.execute(
        f"SELECT * FROM models WHERE pack_id = ? AND id IN ({marks}) ORDER BY relative_path, id",
        (pack_id, *model_ids),
    ).fetchall()


def get_pack(conn: sqlite3.Connection, pack_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM packs WHERE id = ?", (pack_id,)).fetchone()


def record_pack_missing_files(
    conn: sqlite3.Connection, pack_id: int, missing: Sequence[tuple[str, int, str]]
) -> None:
    """Replaces this pack's missing-file list wholesale.

    Replace rather than append: the list describes one extraction, and if
    a pack is ever re-extracted the new attempt's answer is the only
    true one. INSERT OR REPLACE would leave a previous attempt's longer
    list half-standing.
    """
    with conn:
        conn.execute("DELETE FROM pack_missing_files WHERE pack_id = ?", (pack_id,))
        conn.executemany(
            "INSERT INTO pack_missing_files (pack_id, relative_path, size_bytes, reason) VALUES (?, ?, ?, ?)",
            [(pack_id, relative_path, size_bytes, reason) for relative_path, size_bytes, reason in missing],
        )


def list_pack_missing_files(conn: sqlite3.Connection, pack_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT relative_path, size_bytes, reason FROM pack_missing_files "
        "WHERE pack_id = ? ORDER BY relative_path",
        (pack_id,),
    ).fetchall()


def get_model(conn: sqlite3.Connection, model_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM models WHERE id = ?", (model_id,)).fetchone()


def delete_pack(conn: sqlite3.Connection, pack_id: int) -> None:
    """Cascades to models/pack_covers/pack_tags/user_marks via the
    existing ON DELETE CASCADE foreign keys, and to the rendered bytes by
    the explicit delete those cascades cannot reach across an ATTACH.
    Doesn't touch the filesystem - the caller is responsible for removing
    stl_out_path."""
    with conn:
        _forget_pack_images(conn, [pack_id])
        conn.execute("DELETE FROM packs WHERE id = ?", (pack_id,))


def pack_merge_stats(conn: sqlite3.Connection, pack_ids: Sequence[int]) -> dict[int, sqlite3.Row]:
    """Everything the merge confirmation page has to show about each pack
    it is about to absorb, in one query.

    Separate from pack_list_stats rather than folded into it: that one is
    tuned for a 24-card page and returns what a card draws, while this
    one is asked once for a handful of packs and returns what a person
    needs to see before agreeing to a one-way operation - including the
    two things a merge can destroy (a pack-level mark that collides, an
    admin-chosen cover that is one of several).

    Correlated subqueries rather than joins: four independent counts over
    different tables would fan out against each other in a single join.
    """
    if not pack_ids:
        return {}
    placeholders = ",".join("?" * len(pack_ids))
    rows = conn.execute(
        f"""
        SELECT
            p.id AS pack_id,
            (SELECT COUNT(*) FROM models m WHERE m.pack_id = p.id) AS model_count,
            (SELECT COUNT(*) FROM models m JOIN thumbnails t ON t.model_id = m.id
              WHERE m.pack_id = p.id) AS thumbnail_count,
            (SELECT COUNT(*) FROM pack_missing_files f WHERE f.pack_id = p.id) AS missing_file_count,
            (SELECT COUNT(*) FROM user_marks u WHERE u.pack_id = p.id) AS pack_mark_count,
            (SELECT c.relative_path FROM pack_covers c WHERE c.pack_id = p.id) AS cover_relative_path,
            (SELECT c.source FROM pack_covers c WHERE c.pack_id = p.id) AS cover_source
        FROM packs p
        WHERE p.id IN ({placeholders})
        """,
        list(pack_ids),
    ).fetchall()
    return {row["pack_id"]: row for row in rows}


def pack_deletion_summary(conn: sqlite3.Connection, pack_ids: Sequence[int]) -> sqlite3.Row:
    """What deleting these packs takes with them, for Delete Pack's
    confirmation and the dock's Delete...: how many packs, their models and
    their size, how many of their models carry a printed status, a printer,
    a turn, a print technology (as model_deletion_summary counts them), how
    many colour templates their models have, how many people marked one of
    them or one of their models, how many print jobs lose their link, and
    how many print jobs are recorded inside their folders - forgotten at
    the next print scan, with the links a person confirmed. A single pack's
    tags are tags_for_pack's.

    Correlated subqueries, as pack_merge_stats: independent counts over
    different tables would fan out against each other in one join. A
    person who marked two of the packs and three of their models is one
    person, and a print job holding plates from two of them is one job -
    which is why the ids go into a TEMP TABLE rather than chunks of
    `IN (?, ...)` (_chunked): a count per chunk would count them again."""
    with _picked_packs(conn, pack_ids):
        return conn.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM packs p WHERE p.id IN picked_packs) AS pack_count,
                (SELECT COUNT(*) FROM models m WHERE m.pack_id IN picked_packs) AS model_count,
                (SELECT COALESCE(SUM(m.size_bytes), 0) FROM models m WHERE m.pack_id IN picked_packs)
                    AS model_bytes,
                (SELECT COUNT(*) FROM models m
                  WHERE m.pack_id IN picked_packs AND m.printed_status <> 'none') AS printed,
                (SELECT COUNT(*) FROM models m
                  WHERE m.pack_id IN picked_packs AND m.printer_id IS NOT NULL) AS with_printer,
                (SELECT COUNT(*) FROM models m
                  WHERE m.pack_id IN picked_packs AND m.orientation IS NOT NULL) AS turned,
                (SELECT COUNT(*) FROM models m
                  WHERE m.pack_id IN picked_packs AND m.print_technology IS NOT NULL) AS with_technology,
                (SELECT COUNT(*) FROM colour_templates c
                  WHERE c.model_id IN (SELECT id FROM models WHERE pack_id IN picked_packs)) AS colour_templates,
                (SELECT COUNT(DISTINCT u.user_id) FROM user_marks u
                  WHERE u.kind = 'favorite'
                    AND (u.pack_id IN picked_packs
                         OR u.model_id IN (SELECT id FROM models WHERE pack_id IN picked_packs)))
                    AS favorited_by,
                (SELECT COUNT(DISTINCT u.user_id) FROM user_marks u
                  WHERE u.kind = 'wishlist'
                    AND (u.pack_id IN picked_packs
                         OR u.model_id IN (SELECT id FROM models WHERE pack_id IN picked_packs)))
                    AS wishlisted_by,
                (SELECT COUNT(DISTINCT o.print_job_id) FROM print_job_objects o
                  WHERE o.pack_id IN picked_packs) AS print_jobs,
                (SELECT COUNT(*) FROM print_jobs j WHERE EXISTS (
                    SELECT 1 FROM packs p WHERE p.id IN picked_packs
                       AND substr(j.path, 1, length(p.stl_out_path) + 1) = p.stl_out_path || '/'))
                    AS prints_inside
            """
        ).fetchone()


def model_deletion_summary(
    conn: sqlite3.Connection, pack_id: int, *, model_ids: Sequence[int] = (), folder: str | None = None
) -> sqlite3.Row:
    """What deleting some of a pack's models takes with them, for the pack
    page's Delete... and Delete this folder...: the models among
    `model_ids`, or every model below `folder`. How many and their size;
    how many people marked one of them; how many carry a printed status, a
    printer, a turn, a print technology; how many colour templates they
    have; how many print jobs lose their link to one; and how many models
    the pack holds, so a page can tell the whole pack from part of it. For
    a folder, also every file the content index holds below it, models
    included, and their size; and the print jobs recorded inside it, which
    the next print scan forgets - none for ticked models, which are not
    print files.

    pack_deletion_summary's shape, over a TEMP TABLE of the models: a
    person who marked three of them is one person."""
    start, end = _below(folder) if folder else ("", "")
    inside = ""
    if folder:
        pack_path = conn.execute("SELECT stl_out_path FROM packs WHERE id = ?", (pack_id,)).fetchone()
        inside = f"{pack_path[0]}/{folder}/" if pack_path is not None else ""
    with conn:
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS picked_models (model_id INTEGER PRIMARY KEY)")
        conn.execute("DELETE FROM picked_models")
        if folder:
            conn.execute(
                "INSERT INTO picked_models (model_id) SELECT id FROM models "
                "WHERE pack_id = ? AND relative_path >= ? AND relative_path < ?",
                (pack_id, start, end),
            )
        else:
            conn.executemany(
                "INSERT OR IGNORE INTO picked_models (model_id) SELECT id FROM models WHERE id = ? AND pack_id = ?",
                ((model_id, pack_id) for model_id in model_ids),
            )
        try:
            return conn.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM picked_models) AS model_count,
                    (SELECT COALESCE(SUM(m.size_bytes), 0) FROM models m WHERE m.id IN picked_models)
                        AS model_bytes,
                    (SELECT COUNT(DISTINCT u.user_id) FROM user_marks u
                      WHERE u.kind = 'favorite' AND u.model_id IN picked_models) AS favorited_by,
                    (SELECT COUNT(DISTINCT u.user_id) FROM user_marks u
                      WHERE u.kind = 'wishlist' AND u.model_id IN picked_models) AS wishlisted_by,
                    (SELECT COUNT(*) FROM models m
                      WHERE m.id IN picked_models AND m.printed_status <> 'none') AS printed,
                    (SELECT COUNT(*) FROM models m
                      WHERE m.id IN picked_models AND m.printer_id IS NOT NULL) AS with_printer,
                    (SELECT COUNT(*) FROM models m
                      WHERE m.id IN picked_models AND m.orientation IS NOT NULL) AS turned,
                    (SELECT COUNT(*) FROM models m
                      WHERE m.id IN picked_models AND m.print_technology IS NOT NULL) AS with_technology,
                    (SELECT COUNT(*) FROM colour_templates c WHERE c.model_id IN picked_models)
                        AS colour_templates,
                    (SELECT COUNT(DISTINCT o.print_job_id) FROM print_job_objects o
                      WHERE o.model_id IN picked_models) AS print_jobs,
                    (SELECT COUNT(*) FROM models WHERE pack_id = ?) AS pack_model_count,
                    (SELECT COUNT(*) FROM pack_files
                      WHERE pack_id = ? AND relative_path >= ? AND relative_path < ?) AS file_count,
                    (SELECT COALESCE(SUM(size_bytes), 0) FROM pack_files
                      WHERE pack_id = ? AND relative_path >= ? AND relative_path < ?) AS file_bytes,
                    (SELECT COUNT(*) FROM print_jobs WHERE ? <> '' AND substr(path, 1, ?) = ?) AS prints_inside
                """,
                (pack_id, pack_id, start, end, pack_id, start, end, inside, len(inside), inside),
            ).fetchone()
        finally:
            conn.execute("DELETE FROM picked_models")


def holds_anything_below(conn: sqlite3.Connection, pack_id: int, folder: str) -> bool:
    """Whether the library holds a model, or a file in the content index,
    below `folder` of a pack: what the pack page's Delete this folder...
    is drawn for. Two range probes on the (pack_id, relative_path)
    indexes, not a count."""
    start, end = _below(folder)
    return bool(
        conn.execute(
            "SELECT EXISTS (SELECT 1 FROM models WHERE pack_id = ? AND relative_path >= ? AND relative_path < ?)"
            " OR EXISTS (SELECT 1 FROM pack_files WHERE pack_id = ? AND relative_path >= ? AND relative_path < ?)",
            (pack_id, start, end, pack_id, start, end),
        ).fetchone()[0]
    )


def models_shown_for_deletion(
    conn: sqlite3.Connection,
    pack_id: int,
    *,
    model_ids: Sequence[int] = (),
    folder: str | None = None,
    limit: int = -1,
) -> list[sqlite3.Row]:
    """The models a deletion's pop-up shows, in path order, each with
    what its picture needs - whether it has a thumbnail and when it was
    drawn, and what it was found to be when it was found corrupted: the
    models among `model_ids`, or up to `limit` below `folder` that have
    a picture to show, as the pack page's rows draw them
    (search.list_models_with_marks)."""
    if folder:
        start, end = _below(folder)
        where = "m.relative_path >= ? AND m.relative_path < ? AND th.model_id IS NOT NULL AND mc.kind IS NULL"
        params: tuple = (start, end)
    elif model_ids:
        where = f"m.id IN ({', '.join('?' * len(model_ids))})"
        params = tuple(model_ids)
    else:
        return []
    return conn.execute(
        f"""
        SELECT m.id, m.relative_path, m.size_bytes,
               th.model_id IS NOT NULL AS thumbnailed, th.generated_at AS thumbnail_generated_at,
               mc.kind AS corrupted_kind, mc.detail AS corrupted_detail
        FROM models m
        LEFT JOIN thumbnails th ON th.model_id = m.id
        LEFT JOIN model_checks mc ON mc.model_id = m.id
        WHERE m.pack_id = ? AND {where}
        ORDER BY m.relative_path, m.id
        LIMIT ?
        """,
        (pack_id, *params, limit),
    ).fetchall()


#: The two orders a selection is listed in: by name for Delete...'s
#: confirmation, and by category for Show, whose question is where the
#: ticked packs are.
_SELECTION_ORDERS = {
    "name": "p.display_name COLLATE NOCASE, p.id",
    "category": "p.category COLLATE NOCASE, p.display_name COLLATE NOCASE, p.id",
}


def selected_pack_rows(
    conn: sqlite3.Connection, pack_ids: Sequence[int], *, include_hidden: bool = True, order: str = "name"
) -> list[sqlite3.Row]:
    """One row per selected pack - the dock's Show and Delete... - with
    each pack's category, model count and size. An id no pack has any
    more simply has no row: the selection lives in the browser and can
    outlive the packs in it. Nor, unless `include_hidden`, does a hidden
    pack: Show is for every account, and a pack hidden from viewers is not
    shown to one by being ticked (visible_to_viewers_sql)."""
    visible = "" if include_hidden else f"AND {visible_to_viewers_sql('p')}"
    with _picked_packs(conn, pack_ids):
        return conn.execute(
            f"""
            SELECT p.id, p.display_name, p.category, p.stl_out_path, p.folder_id, p.print_technology,
                   (SELECT COUNT(*) FROM models m WHERE m.pack_id = p.id) AS model_count,
                   (SELECT COALESCE(SUM(m.size_bytes), 0) FROM models m WHERE m.pack_id = p.id) AS model_bytes
            FROM packs p
            WHERE p.id IN picked_packs {visible}
            ORDER BY {_SELECTION_ORDERS[order]}
            """
        ).fetchall()


def library_folders_of_packs(conn: sqlite3.Connection, pack_ids: Sequence[int]) -> list[int | None]:
    """The libraries the packs that still exist among `pack_ids` are in,
    each once; None among them for a pack in none."""
    with _picked_packs(conn, pack_ids):
        return [
            row[0]
            for row in conn.execute("SELECT DISTINCT p.folder_id FROM packs p WHERE p.id IN picked_packs")
        ]


@contextmanager
def _picked_packs(conn: sqlite3.Connection, pack_ids: Sequence[int]) -> Iterator[None]:
    """The ids as TEMP TABLE `picked_packs` for the length of one read, the
    shape _delete_units_not_in uses for a list that can be long. TEMP is
    per connection, and the WebUI's is per request."""
    with conn:
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS picked_packs (pack_id INTEGER PRIMARY KEY)")
        conn.execute("DELETE FROM picked_packs")
        conn.executemany("INSERT OR IGNORE INTO picked_packs (pack_id) VALUES (?)", ((i,) for i in pack_ids))
        try:
            yield
        finally:
            conn.execute("DELETE FROM picked_packs")


MERGED_PACK_KIND = "merged"


@dataclass(frozen=True)
class MergeCounts:
    """What merge_packs actually moved, so the caller can report it
    rather than asserting it happened."""

    pack_id: int
    models_moved: int = 0
    missing_files_moved: int = 0
    #: `_img_` files the archives carried in.
    original_images_moved: int = 0
    tags_moved: int = 0
    marks_moved: int = 0
    # Pack-level marks that collided: the same user had favorited (or
    # wishlisted) two of the packs being merged, and one pack can carry
    # one such mark. Reported rather than silently swallowed - it is the
    # only information a merge destroys that nobody chose to destroy.
    marks_dropped: int = 0


def merge_packs(
    conn: sqlite3.Connection,
    *,
    unit_id: str,
    display_name: str,
    stl_out_path: str,
    source_names: str,
    run_id: str,
    accepted_at: str,
    print_technology: str | None,
    dest_manifest_hash: str | None,
    sources: Sequence[tuple[int, str]],
    merged_by: int | None,
    cover: tuple[str, str, str, str | None] | None = None,
    just_imported: bool = False,
) -> MergeCounts:
    """Several packs become ONE pack: a new row, and the old packs
    demoted to subfolders inside it (architecture.md, "Merging several
    packs into one"). `sources` is (pack_id, subfolder_name) in the
    order the folders were moved, subfolder_name "" for one whose files
    went in the merged pack itself; `cover` is (relative_path, source,
    source_sha1, video_path) already re-prefixed, or None to let cover
    detection run afterwards.

    The database half only. The caller has already moved the folders -
    this function never touches the filesystem, and it is the caller's
    job to undo those moves if this raises.

    THE ORDER IS THE WHOLE POINT, and it is the opposite of the obvious
    one. `models` is `ON DELETE CASCADE` from `packs`, and `thumbnails`
    is `ON DELETE CASCADE` from `models` - so deleting the old packs
    first and re-adding their models second silently discards every
    rendered thumbnail they had (63 of them for the four Michael Jameson
    packs that motivated this). Re-POINTING the models instead keeps
    `models.id` stable, so thumbnails, printed status and printer
    assignments all survive a merge untouched. The old rows are deleted
    LAST, when they own nothing.

    One transaction, because a half-merged library has no honest state:
    models in the new pack and rows still claiming them, or the reverse.

    The merged pack is hidden when any of the packs was
    (handover.hidden_from), by its own mark or its category's: nothing an
    admin hid is shown by a merge. `just_imported` is a pack set's, whose
    packs its run put in `_UNSORTED` a moment ago: that category's mark is
    no choice about them.

    Its name is the one chosen for it (`chosen_name`): a person typed it,
    on the merge form or as a pack set's name, and the naming rules never
    rename it.

    What is deliberately NOT carried across:

    - `source_hash` is NULL. It hashes ONE source archive's bytes and a
      merged pack has no single source; leaving one of the four in place
      would make find_pack_by_source_hash answer ALREADY_IN_LIBRARY for
      that archive and point at a pack whose folder no longer matches it -
      and that answer tells the operator to delete the download as
      redundant. The consequence is stated in architecture.md: re-download
      any of the merged archives and the tool treats it as new content,
      until the content index can say otherwise.
    - Each old pack's `accepted_at`, `unit_id` and `kind`. The caller
      decides what the new row's accepted_at means; the rest describe
      how a pack ARRIVED, and a merged pack arrived by being merged.
    - Who attached each tag, and when. Every tag the old packs carried is
      attached to the new pack BY `merged_by` - the admin performing the
      merge - at the moment of the merge. Until then the rows came across
      with no author at all, which `tags.viewer_may_rename` reads as
      "somebody else's"; and several packs becoming one can carry one tag
      from two authors, of whom the new row could keep only one.
      `merged_by` is required rather than defaulted so that no caller can
      leave it out by accident: None only where there is no acting
      account, as with add_tag_to_packs.

    Raises PackConflictError if the new row collides on unit_id or
    stl_out_path, with the whole merge rolled back.
    """
    # One moment for every tag this merge attaches: they are one act.
    merged_at = _now_iso()
    try:
        with conn:
            cur = conn.execute(
                f"""
                INSERT INTO packs
                    (unit_id, display_name, kind, stl_out_path, source_names,
                     marketing_strings_db_version, run_id, accepted_at, print_technology,
                     source_hash, dest_manifest_hash, category, chosen_name, folder_id, hidden)
                VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, NULL, ?, ?, ?, {folder_of_path_sql("?")}, ?)
                """,
                (
                    unit_id,
                    display_name,
                    MERGED_PACK_KIND,
                    stl_out_path,
                    source_names,
                    run_id,
                    accepted_at,
                    print_technology,
                    dest_manifest_hash,
                    category_of_pack_path(stl_out_path),
                    # Typed by a person, on the merge form or as a pack
                    # set's name: the name chosen for it.
                    display_name,
                    stl_out_path,
                    # Hidden when any of them was.
                    int(
                        handover.hidden_from(
                            conn,
                            [source_id for source_id, _ in sources],
                            None if just_imported else category_of_pack_path(stl_out_path),
                        )
                    ),
                ),
            )
            pack_id = cur.lastrowid
            assert pack_id is not None

            models = missing = originals = 0
            for source_id, subfolder in sources:
                # "" for a pack whose files went in the merged pack
                # itself: its paths stay as they were.
                prefix = f"{subfolder}/" if subfolder else ""
                # A print recorded in the folder, now a subfolder of the
                # new one; its links name ids.
                handover.prints_follow(conn, _pack_path(conn, source_id), f"{stl_out_path}/{prefix}".rstrip("/"))
                models += conn.execute(
                    "UPDATE models SET pack_id = ?, relative_path = ? || relative_path "
                    "WHERE pack_id = ?",
                    (pack_id, prefix, source_id),
                ).rowcount
                # Carried, not dropped: these rows are the only record
                # that an extraction could not deliver everything, and
                # reconcile deliberately never rebuilds them.
                missing += conn.execute(
                    "UPDATE pack_missing_files SET pack_id = ?, relative_path = ? || relative_path "
                    "WHERE pack_id = ?",
                    (pack_id, prefix, source_id),
                ).rowcount
                # And which `_img_` files the archive carried in, for
                # the same reason and by the same rule: they travel with
                # the folder they describe. Nothing else can reconstruct
                # them - intake is the only moment their origin is
                # knowable.
                originals += conn.execute(
                    "UPDATE pack_original_images SET pack_id = ?, relative_path = ? || relative_path "
                    "WHERE pack_id = ?",
                    (pack_id, prefix, source_id),
                ).rowcount
                # The content index, by the same rule: the files did not
                # change, only the folder they sit in, so reading them
                # all again would buy nothing.
                conn.execute(
                    "UPDATE pack_files SET pack_id = ?, relative_path = ? || relative_path "
                    "WHERE pack_id = ?",
                    (pack_id, prefix, source_id),
                )

            # What a person made on each - its tags, by the admin merging,
            # the tags a viewer hid, its marks, and every print linked to
            # it - now the merged pack's (library_db/handover.py).
            given = handover.pack_goes(
                conn,
                [source_id for source_id, _ in sources],
                [pack_id],
                tags=handover.By(merged_by, merged_at),
            )

            if cover is not None:
                relative_path, source, source_sha1, video_path = cover
                conn.execute(
                    "INSERT INTO pack_covers (pack_id, relative_path, source, source_sha1, video_path) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (pack_id, relative_path, source, source_sha1, video_path),
                )

            # Last, and only now: they own no models, so the models ->
            # thumbnail_failures cascade has nothing left to reach, and
            # neither does the explicit thumbnail delete below - which is
            # the point. What it DOES still have to reach is each source
            # pack's own cover image, whose row cascades away with the
            # pack while its bytes sit across an ATTACH.
            source_ids = [source_id for source_id, _ in sources]
            # Indexed only if every pack it was made of was: one that was
            # not brings files no row describes, and the next pass has to
            # know to read them.
            placeholders = ", ".join("?" for _ in source_ids)
            if not conn.execute(
                f"SELECT 1 FROM packs WHERE id IN ({placeholders}) AND files_indexed_at IS NULL",
                source_ids,
            ).fetchone():
                conn.execute("UPDATE packs SET files_indexed_at = ? WHERE id = ?", (_now_iso(), pack_id))
            # The rows it was made of are its own now: their sum is its
            # size, or it has none until the next pass finishes it.
            keep_pack_size(conn, pack_id)
            _forget_pack_images(conn, source_ids)
            conn.executemany("DELETE FROM packs WHERE id = ?", [(sid,) for sid in source_ids])
    except sqlite3.IntegrityError as e:
        raise PackConflictError(f"cannot record the merged pack at {stl_out_path}: {e}") from e

    return MergeCounts(
        pack_id=pack_id,
        models_moved=models,
        missing_files_moved=missing,
        original_images_moved=originals,
        tags_moved=given.tags,
        marks_moved=given.marks,
        marks_dropped=given.marks_dropped,
    )


#: `packs.kind` of a pack that was a folder of another pack until an admin
#: moved it out: how it arrived, as `merged` and `adopted` say of theirs.
SPLIT_PACK_KIND = "split"


def split_unit_id(relative_path: str, library_id: int, run_id: str) -> str:
    """A pack made from a folder of another: its own namespace, as
    `adopted-` and `merged-` are, keyed on the library like theirs - and
    on the run, so a later move to a path a pack once moved out to cannot
    collide with that pack's row, which keeps its unit_id when it moves
    on. Move to category's, and a reading's for a folder moved out by
    hand."""
    keyed = relative_path if library_id == 1 else f"{library_id}:{relative_path}"
    return "split-" + hashlib.sha1(f"{keyed}\0{run_id}".encode("utf-8")).hexdigest()

def packs_added_since(conn: sqlite3.Connection, folder_id: int, moment: str) -> dict[str, int]:
    """One library's packs made after `moment` (an ISO time), counted by
    what made them - the first word of their run id, which every writer
    follows with the UTC moment it ran (`run-20261003T132557Z-1c6332ba`,
    `reconcile-...`, `merge-...`, `split-...`). What the Libraries page says
    changed since a library's import (library_import.since_line)."""
    stamp = datetime.fromisoformat(moment).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    rows = conn.execute(
        """
        SELECT substr(run_id, 1, instr(run_id, '-') - 1) AS origin, COUNT(*)
        FROM packs
        WHERE folder_id = ?
          AND substr(run_id, instr(run_id, '-') + 1, 16)
              GLOB '[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z'
          AND substr(run_id, instr(run_id, '-') + 1, 16) > ?
        GROUP BY origin
        """,
        (folder_id, stamp),
    ).fetchall()
    return dict(rows)


#: The tables whose rows a folder moving out of its pack takes with it,
#: each keyed (pack_id, relative_path): the models (and through their
#: ids, thumbnails, printed status, printer, turn and marks), the content
#: index, and the two records only an intake could write.
_FOLDER_PATH_TABLES = ("models", "pack_files", "pack_missing_files", "pack_original_images")


def move_folder_out(
    conn: sqlite3.Connection,
    *,
    host_id: int,
    folder: str,
    stl_out_path: str,
    unit_id: str,
    run_id: str,
    keep_tags: bool,
    moved_by: int | None,
) -> int:
    """One top-level folder of a pack made a pack of its own, at
    `stl_out_path`, where the caller has already moved it: the merge run
    backwards. Returns the new pack's id.

    The database half only, in one transaction, and like merge_packs it
    re-points rows rather than re-creating them: a model row made again
    is a thumbnail rendered again. Every row under `folder/` moves to the
    new pack with that prefix taken off its path.

    The new row takes from its host what describes the content rather than
    the folder: its date added, print technology, hidden flag (a new pack
    inherits its master pack's) and source archive names. Not its source
    hash, which is one archive's bytes, nor its manifest hash, which
    describes the host's whole folder. Indexed if the host was, since the
    index rows came along.

    A cover chosen by an admin inside the folder goes with it, bytes and
    all, and stays chosen; an automatic one is dropped from the host, for
    the caller to find again on both. Kept tags are attached by `moved_by`
    at this moment, the merge's rule, and a tag a viewer hid on the host
    stays hidden for them. With no `moved_by` - a reading carrying a
    folder moved out by hand - each kept tag stays whoever's it was, from
    when it was put there.

    Raises PackConflictError, with nothing written, if the new row
    collides on unit_id or stl_out_path.
    """
    start, end = _below(folder)
    strip = len(start) + 1
    old_path_row = conn.execute("SELECT stl_out_path FROM packs WHERE id = ?", (host_id,)).fetchone()
    if old_path_row is None:
        raise PackConflictError(f"pack {host_id} is no longer in the library")
    old_folder = f"{old_path_row[0]}/{folder}"
    moved_at = _now_iso()
    try:
        with conn:
            cur = conn.execute(
                f"""
                INSERT INTO packs
                    (unit_id, display_name, kind, stl_out_path, source_names,
                     marketing_strings_db_version, run_id, accepted_at, print_technology,
                     source_hash, dest_manifest_hash, category, folder_id, hidden, files_indexed_at)
                SELECT ?, ?, ?, ?, source_names, NULL, ?, accepted_at, print_technology,
                       NULL, NULL, ?, {folder_of_path_sql("?")}, ?, files_indexed_at
                FROM packs WHERE id = ?
                """,
                (
                    unit_id,
                    PurePosixPath(stl_out_path).name,
                    SPLIT_PACK_KIND,
                    stl_out_path,
                    run_id,
                    category_of_pack_path(stl_out_path),
                    stl_out_path,
                    # Hidden when its host is.
                    int(handover.hidden_from(conn, [host_id], category_of_pack_path(stl_out_path))),
                    host_id,
                ),
            )
            pack_id = cur.lastrowid
            assert pack_id is not None
            for table in _FOLDER_PATH_TABLES:
                conn.execute(
                    f"UPDATE {table} SET pack_id = ?, relative_path = substr(relative_path, ?) "
                    "WHERE pack_id = ? AND relative_path >= ? AND relative_path < ?",
                    (pack_id, strip, host_id, start, end),
                )
            # What a person made: its models' prints name the new pack, a
            # print recorded inside the folder follows it, and the host's
            # tags come along when kept (library_db/handover.py).
            handover.links_follow(conn, host_id, pack_id)
            handover.prints_follow(conn, old_folder, stl_out_path)
            _cover_out_of(conn, host_id, pack_id, folder)
            if keep_tags:
                by = handover.AS_PUT if moved_by is None else handover.By(moved_by, moved_at)
                handover.tags_follow(conn, host_id, pack_id, tags=by)
            # The rows each now owns are its size.
            keep_pack_size(conn, pack_id)
            keep_pack_size(conn, host_id)
    except sqlite3.IntegrityError as e:
        raise PackConflictError(f"cannot record the pack at {stl_out_path}: {e}") from e
    return pack_id


def move_folder_into(conn: sqlite3.Connection, *, host_id: int, folder: str, target_id: int, under: str) -> int:
    """A folder of one pack, moved by hand to `under` inside another,
    carried there with its rows: the database half of what the person did,
    in one transaction, as move_folder_out carries one made a pack of its
    own. Every row under `folder/` - its models, with their ids and so
    their thumbnails, marks, printed status, turns and checks; its index
    rows; its missing files and its author's pictures - moves to the
    target with `under` in place of `folder`. The print links of its
    models follow them, and a print file recorded inside it follows its
    file. Tags are the packs' own and stay. The host's cover, when it was
    in the folder, is dropped, for the reading to find again. Returns how
    many models moved.

    Raises PackConflictError, with nothing written, when a row is already
    at one of the new paths."""
    start, end = _below(folder)
    strip = len(start) + 1
    rows = conn.execute("SELECT id, stl_out_path FROM packs WHERE id IN (?, ?)", (host_id, target_id)).fetchall()
    paths = {row["id"]: row["stl_out_path"] for row in rows}
    if host_id not in paths or target_id not in paths:
        raise PackConflictError("one of the packs is no longer in the library")
    try:
        with conn:
            moved = conn.execute(
                "SELECT COUNT(*) FROM models WHERE pack_id = ? AND relative_path >= ? AND relative_path < ?",
                (host_id, start, end),
            ).fetchone()[0]
            for table in _FOLDER_PATH_TABLES:
                conn.execute(
                    f"UPDATE {table} SET pack_id = ?, relative_path = ? || substr(relative_path, ?) "
                    "WHERE pack_id = ? AND relative_path >= ? AND relative_path < ?",
                    (target_id, under + "/", strip, host_id, start, end),
                )
            handover.links_follow(conn, host_id, target_id)
            handover.prints_follow(conn, f"{paths[host_id]}/{folder}", f"{paths[target_id]}/{under}")
            cover = conn.execute(
                "SELECT relative_path, video_path FROM pack_covers WHERE pack_id = ?", (host_id,)
            ).fetchone()
            if cover is not None and any(path is not None and path.startswith(start) for path in cover):
                _forget_cover_images(conn, [host_id])
                conn.execute("DELETE FROM pack_covers WHERE pack_id = ?", (host_id,))
            keep_pack_size(conn, host_id)
            keep_pack_size(conn, target_id)
    except sqlite3.IntegrityError as e:
        raise PackConflictError(f"a row is already where {folder} would go: {e}") from e
    return moved


def _cover_out_of(conn: sqlite3.Connection, host_id: int, pack_id: int, folder: str) -> None:
    """The host's cover, when it is in `folder`: an admin's choice goes
    with the folder, its rendered bytes too; an automatic pick is dropped
    for the caller to find again. Inside the caller's transaction.

    A video's poster is not inside the video's folder but in the pack
    root's `_img_` (previews_folder.poster_of), so a video cover is in the
    folder by its `video_path`, and moves with a poster path of the new
    pack's - drawn again by the caller, as the poster file stays behind.
    """
    row = conn.execute("SELECT * FROM pack_covers WHERE pack_id = ?", (host_id,)).fetchone()
    if row is None:
        return
    below = folder + "/"
    video = row["video_path"]
    if video is not None:
        if not video.startswith(below):
            return
        new_video = video[len(below) :]
        new_path = previews_folder.poster_of(new_video)
    elif row["relative_path"].startswith(below):
        new_video, new_path = None, row["relative_path"][len(below) :]
    else:
        return
    if row["source"] != "admin":
        _forget_cover_images(conn, [host_id])
        conn.execute("DELETE FROM pack_covers WHERE pack_id = ?", (host_id,))
        return
    conn.execute(
        "UPDATE pack_covers SET pack_id = ?, relative_path = ?, video_path = ? WHERE pack_id = ?",
        (pack_id, new_path, new_video, host_id),
    )
    conn.execute("UPDATE images.pack_cover_images SET pack_id = ? WHERE pack_id = ?", (pack_id, host_id))


def forget_folder_in_pack(conn: sqlite3.Connection, pack_id: int, folder: str) -> int:
    """A folder deleted from a pack: its rows go with it, in one
    transaction - its models and their thumbnails, its index, its intake
    records - and the pack's cover, when it was made from the folder, for
    the caller to find again. Returns how many models went. The caller
    has removed the folder.

    Two kinds of caller. A copy removed because every file in it is
    already held elsewhere (execution/copies.py) has first handed over,
    or kept the folder for, whatever a person did there. A folder an
    admin chose on the pack's page (execution/pack_file_deletion.py)
    loses it, as its pop-up said first: the marks go with the models, and
    the print links are let go."""
    start, end = _below(folder)
    in_folder = "pack_id = ? AND relative_path >= ? AND relative_path < ?"
    with conn:
        model_ids = [
            row[0] for row in conn.execute(f"SELECT id FROM models WHERE {in_folder}", (pack_id, start, end))
        ]
        _forget_model_images(conn, model_ids)
        for table in _FOLDER_PATH_TABLES:
            conn.execute(f"DELETE FROM {table} WHERE {in_folder}", (pack_id, start, end))
        cover = conn.execute(
            "SELECT relative_path, video_path FROM pack_covers WHERE pack_id = ?", (pack_id,)
        ).fetchone()
        if cover is not None and any(
            path is not None and path.startswith(start) for path in (cover["relative_path"], cover["video_path"])
        ):
            _forget_cover_images(conn, [pack_id])
            conn.execute("DELETE FROM pack_covers WHERE pack_id = ?", (pack_id,))
        keep_pack_size(conn, pack_id)
    return len(model_ids)


def remove_emptied_pack(conn: sqlite3.Connection, host_id: int, moved_ids: Sequence[int]) -> handover.Given:
    """A pack whose every folder has moved out, and nothing else is left in
    it, removed - and first what a user made on it given to every pack that
    moved out of it (library_db/handover.py): its favourite and wishlist
    marks, so nobody's mark disappears with it, and a print linked to it to
    the one pack that moved out of it, or let go when several did. Its tags
    were given at the move, or cleared, as the admin chose. Returns what
    was given. The caller has removed its folder.
    """
    with conn:
        given = handover.pack_goes(conn, [host_id], moved_ids, tags=None)
        _forget_pack_images(conn, [host_id])
        conn.execute("DELETE FROM packs WHERE id = ?", (host_id,))
    return given


def set_pack_hidden(conn: sqlite3.Connection, pack_ids: Sequence[int], *, hidden: bool) -> int:
    """Hide or show a whole selection in one transaction, returning how
    many packs it applied to. Ids that name no pack are dropped, for the
    same reason set_pack_marks drops them: a selection held in the
    browser outlives the packs in it."""
    ids = list(dict.fromkeys(pack_ids))
    if not ids:
        return 0
    applied = 0
    with conn:
        for chunk in _chunked(ids):
            placeholders = ",".join("?" * len(chunk))
            live = [row[0] for row in conn.execute(f"SELECT id FROM packs WHERE id IN ({placeholders})", chunk)]
            if not live:
                continue
            applied += len(live)
            conn.execute(
                f"UPDATE packs SET hidden = ? WHERE id IN ({','.join('?' * len(live))})",
                [1 if hidden else 0, *live],
            )
    return applied
