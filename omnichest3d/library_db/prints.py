"""What was PRINTED: the print archive's jobs and their objects, and
each printer's own history of runs.

A print job is evidence that a model was printed, on a named machine,
at a measurable cost - not a model, and deliberately not a `models` row
(architecture.md, "The print archive").
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path


from omnichest3d.rendering.print_job_metadata import PrintJobMetadata

from omnichest3d.library_db.common import _FTS_MIN_FRAGMENT, _now_iso, visible_to_viewers_sql
from omnichest3d.library_db.printers import RETIRED


# --- Print jobs: what was printed ------------------------------------
#
# Schema version 21. See the two CREATE TABLEs above for the shape, and
# architecture.md, "The print archive" for the component these
# are the store half of. Nothing here walks a
# directory or opens a gcode - that is the scanner's job, and keeping it
# out means every function below is testable with a dict.

#: The `link_state` for "exactly one pack, and here it is" - however
#: that was arrived at. Since schema 22 a person's answer is
#: `confirmed_at` rather than a state of its own, so this is what a
#: settled choice records as well.
UNIQUE_LINK = "unique"

#: The state an object with no link carries. Not NULL: "nothing matched"
#: is an answer, and for 31% of the real object names it is the correct
#: and permanent one.
UNMATCHED_LINK = "unmatched"

#: `print_jobs.picture_at` of a job whose file carries no picture. NULL is
#: "not known", which has the file read again.
NO_PICTURE = ""

#: Every column of `print_jobs` that comes from a PrintJobMetadata field of
#: the same name. Written out rather than derived from the dataclass by
#: reflection, so that adding a reader field does not silently change
#: the database, and so this list is greppable from the SQL above.
_PRINT_JOB_METADATA_COLUMNS = (
    "technology",
    "slicer",
    "print_seconds",
    "filament_mm",
    "material_cm3",
    "material_g",
    "material_cost",
    "printer_profile",
    "printer_model",
    "nozzle_mm",
    "gcode_flavor",
    "bed_shape",
    "max_print_height_mm",
    "print_profile",
    "layer_height_mm",
    "first_layer_height_mm",
    "infill_percent",
    "infill_pattern",
    "perimeters",
    "supports",
    "vase_mode",
    "filament_profile",
    "filament_type",
    "filament_vendor",
    "filament_colour",
    "nozzle_temp_c",
    "bed_temp_c",
)


def print_job_is_current(
    conn: sqlite3.Connection, path: str, size_bytes: int, modified_at: str
) -> bool:
    """Whether the stored row already describes this exact file, so the
    scanner can skip opening it.

    Size AND mtime, not either alone: a re-slice of the same plate with
    one setting changed very often lands on the same byte count, and a
    copied archive very often lands on the same mtime.

    **And its picture is there, or the file is known to carry none**
    (`picture_at`). The pictures are in a file of their own, which a
    library restored without them does not have, and nothing but a
    reading of the print file brings one back.
    """
    row = conn.execute(
        """
        SELECT j.picture_at, i.generated_at
        FROM print_jobs j
        LEFT JOIN images.print_job_previews i INDEXED BY idx_print_previews_made ON i.print_job_id = j.id
        WHERE j.path = ? AND j.size_bytes = ? AND j.modified_at = ?
        """,
        (path, size_bytes, modified_at),
    ).fetchone()
    if row is None or row["picture_at"] is None:
        return False
    return row["picture_at"] in (NO_PICTURE, row["generated_at"])


def upsert_print_job(
    conn: sqlite3.Connection,
    *,
    path: str,
    size_bytes: int,
    modified_at: str,
    metadata: PrintJobMetadata,
) -> int:
    """Store one job and the objects it printed, replacing whatever was
    there under the same path. Returns the row id.

    `metadata` is taken whole rather than as twenty-six keyword
    arguments - the same shape record_pack_scan takes a `PackScan`. The
    import is safe in this direction and only this one:
    `rendering/gcode_metadata.py` is pure and depends on nothing in the
    project.

    **A person's `confirmed` link survives a re-slice.** The object rows
    are rebuilt from what the file says now, but any name that is still
    on the plate keeps the link and the state it already had if that
    state was `confirmed`. Without this, re-slicing one object of a
    twelve-object plate at a different layer height would silently
    discard every link a person had made on it - and a re-scan is
    automatic, so nobody would be told.

    Everything else about the objects IS rebuilt, `unique` links
    included: those were derived from a name, and if the name changed
    the derivation has to run again.

    Its picture is not known until record_print_job_preview says so: a
    reading stopped between the two leaves the file to be read again.
    """
    settings = metadata.settings or None
    values = {column: getattr(metadata, column) for column in _PRINT_JOB_METADATA_COLUMNS}
    values.update(
        path=path,
        size_bytes=size_bytes,
        modified_at=modified_at,
        read_at=_now_iso(),
        objects_complete=1 if metadata.objects_complete else 0,
        settings_json=json.dumps(settings, sort_keys=True) if settings else None,
        picture_at=None,
    )
    columns = list(values)
    assignments = ", ".join(f"{column} = excluded.{column}" for column in columns if column != "path")

    with conn:
        confirmed = _confirmed_links(conn, path)
        conn.execute(
            f"""
            INSERT INTO print_jobs ({", ".join(columns)})
            VALUES ({", ".join(":" + column for column in columns)})
            ON CONFLICT(path) DO UPDATE SET {assignments}
            """,
            values,
        )
        print_job_id = conn.execute(
            "SELECT id FROM print_jobs WHERE path = ?", (path,)
        ).fetchone()[0]
        conn.execute("DELETE FROM print_job_objects WHERE print_job_id = ?", (print_job_id,))
        conn.executemany(
            """
            INSERT INTO print_job_objects
                (print_job_id, name, copies, model_id, pack_id, link_state, confirmed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    print_job_id,
                    obj.name,
                    obj.copies,
                    *confirmed.get(obj.name, (None, None, UNMATCHED_LINK, None)),
                )
                for obj in metadata.objects
            ],
        )
        # Schema 93: a sliced 3MF's filaments, and its colours given to
        # its project again, since the file may be another print now
        # (execution/print_colours.py).
        conn.execute("DELETE FROM print_job_filaments WHERE print_job_id = ?", (print_job_id,))
        conn.executemany(
            "INSERT INTO print_job_filaments (print_job_id, slot, colour, material, name) VALUES (?, ?, ?, ?, ?)",
            [(print_job_id, f.slot, f.colour, f.material, f.name) for f in metadata.filaments],
        )
        conn.execute("DELETE FROM print_job_projects WHERE print_job_id = ?", (print_job_id,))
    return print_job_id


def _confirmed_links(conn: sqlite3.Connection, path: str) -> dict[str, tuple]:
    """`{name: (model_id, pack_id, link_state, confirmed_at)}` for the
    answers a person gave on this job, so upsert_print_job can carry
    them over a re-slice."""
    rows = conn.execute(
        """
        SELECT o.name, o.model_id, o.pack_id, o.link_state, o.confirmed_at
        FROM print_job_objects o
        JOIN print_jobs j ON j.id = o.print_job_id
        WHERE j.path = ? AND o.confirmed_at IS NOT NULL
        """,
        (path,),
    ).fetchall()
    return {
        row["name"]: (row["model_id"], row["pack_id"], row["link_state"], row["confirmed_at"])
        for row in rows
    }


def get_print_job(conn: sqlite3.Connection, print_job_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM print_jobs WHERE id = ?", (print_job_id,)).fetchone()


#: The prints whose file is in the folder of a pack that viewers do not see: the
#: file's path names the pack, and its picture shows it. From the packs' side,
#: since few are hidden and a folder's prints are one stretch of the paths' index.
HIDDEN_PRINTS_SQL = (
    "SELECT held.id FROM packs p JOIN print_jobs held "  # noqa: S608 - no value in it
    "ON held.path > p.stl_out_path || '/' AND held.path < p.stl_out_path || '0' "
    f"WHERE NOT {visible_to_viewers_sql()}"
)


def prints_hidden_from_viewers(conn: sqlite3.Connection) -> frozenset[int]:
    """The ids of those prints, for a page that shows a print beside something
    else: a printer's runs, a color template."""
    return frozenset(row[0] for row in conn.execute(HIDDEN_PRINTS_SQL))


def get_visible_print_job(
    conn: sqlite3.Connection, print_job_id: int, *, include_hidden: bool
) -> sqlite3.Row | None:
    """get_print_job, plus the visibility rule of packs (packs.get_visible_pack)."""
    clause = "" if include_hidden else f" AND id NOT IN ({HIDDEN_PRINTS_SQL})"
    return conn.execute(f"SELECT * FROM print_jobs WHERE id = ?{clause}", (print_job_id,)).fetchone()  # noqa: S608


def print_job_settings(conn: sqlite3.Connection, print_job_id: int) -> dict[str, str]:
    """The full slicing profile back out of `settings_json`. Empty for a
    job whose file carried none, which is 3% of the real archive - and
    empty rather than None so a caller can iterate it either way."""
    row = conn.execute(
        "SELECT settings_json FROM print_jobs WHERE id = ?", (print_job_id,)
    ).fetchone()
    if row is None or row["settings_json"] is None:
        return {}
    return json.loads(row["settings_json"])


def list_print_job_objects(conn: sqlite3.Connection, print_job_id: int) -> list[sqlite3.Row]:
    """Plate order - the order the reader saw them, which is the order
    they appear in the job's own thumbnail."""
    return conn.execute(
        "SELECT * FROM print_job_objects WHERE print_job_id = ? ORDER BY id",
        (print_job_id,),
    ).fetchall()


def _print_job_filters(
    printer: str | None,
    filament: str | None,
    terms: Sequence[str] | None,
    technology: str | None = None,
    include_hidden: bool = True,
) -> tuple[str, list]:
    """The prints page's WHERE clause and its parameters.

    `printer_profile`, `filament_type` and `technology` are matched
    exactly, because they come from the page's own chips rather than
    from typing - a chip that offers a value and then does not select it
    is worse than no chip. Free text is matched against the job's path
    AND its objects, since a person looking for "benchy" may be thinking
    of either. `include_hidden` is the caller's answer to "is this an admin?".
    """
    clauses: list[str] = [] if include_hidden else [f"j.id NOT IN ({HIDDEN_PRINTS_SQL})"]
    params: list = []
    if printer:
        clauses.append("j.printer_profile = ?")
        params.append(printer)
    if filament:
        clauses.append("j.filament_type = ?")
        params.append(filament)
    if technology:
        clauses.append("j.technology = ?")
        params.append(technology)
    for term in terms or ():
        clauses.append(
            "(j.path LIKE ? ESCAPE '\\' OR EXISTS ("
            "SELECT 1 FROM print_job_objects o WHERE o.print_job_id = j.id "
            "AND o.name LIKE ? ESCAPE '\\'))"
        )
        params += [term, term]
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def list_print_jobs(
    conn: sqlite3.Connection,
    *,
    printer: str | None = None,
    filament: str | None = None,
    name_terms: Sequence[str] | None = None,
    technology: str | None = None,
    include_hidden: bool = True,
    sort: str | None = None,
    limit: int = 200,
    offset: int = 0,
) -> list[sqlite3.Row]:
    """Newest file first, with a preview flag and the objects it printed.

    `modified_at` and not `read_at`: the question a person browsing a
    print archive asks is when the job was made, not when this tool got
    round to reading it. The `j.id` tiebreak makes the order total, which
    a paged order has to be or it repeats and drops rows across pages.
    """
    where, params = _print_job_filters(printer, filament, name_terms, technology, include_hidden)
    return conn.execute(
        f"""
        SELECT
            j.*,
            pv.print_job_id IS NOT NULL AS has_preview,
            (SELECT GROUP_CONCAT(o.name, ' + ') FROM print_job_objects o
             WHERE o.print_job_id = j.id) AS object_names,
            (SELECT COUNT(*) FROM print_job_objects o
             WHERE o.print_job_id = j.id AND o.link_state = 'ambiguous') AS ambiguous_objects
        FROM print_jobs j
        LEFT JOIN images.print_job_previews pv ON pv.print_job_id = j.id
        {where}
        ORDER BY {print_job_sort_terms(sort)}
        LIMIT ? OFFSET ?
        """,
        (*params, limit, offset),
    ).fetchall()


def count_print_jobs_matching(
    conn: sqlite3.Connection,
    *,
    printer: str | None = None,
    filament: str | None = None,
    name_terms: Sequence[str] | None = None,
    technology: str | None = None,
    include_hidden: bool = True,
) -> int:
    where, params = _print_job_filters(printer, filament, name_terms, technology, include_hidden)
    return conn.execute(f"SELECT COUNT(*) FROM print_jobs j{where}", params).fetchone()[0]


#: The file name, not the path: the list shows the basename, so an
#: order built from the whole path would put `Zebra.gcode` above
#: `Aardvark.gcode` because of the folder above them. Verified against
#: all 790 real rows to agree with Python's `path.rsplit("/")[-1]`; the
#: trick is `rtrim` against the path's own non-slash characters, which
#: can only stop at the last separator.
_PRINT_JOB_BASENAME = "replace(j.path, rtrim(j.path, replace(j.path, '/', '')), '')"

#: What a column header sorts by. Same shape as `_SORTS` for packs: the
#: direction here is the one a first click gives, and a "-" prefix flips
#: it. `weight` deliberately falls back to volume, because a resin job
#: states millilitres where an FDM one states grams - within a
#: technology the order is exact, and across the two it is close (resin
#: is about 1.1 g/ml) rather than a claim.
_PRINT_JOB_SORTS: dict[str, tuple[tuple[str, str], ...]] = {
    "name": ((_PRINT_JOB_BASENAME + " COLLATE NOCASE", "ASC"),),
    "printer": (("j.printer_profile COLLATE NOCASE", "ASC"),),
    "time": (("j.print_seconds", "DESC"),),
    "material": (("j.filament_type COLLATE NOCASE", "ASC"),),
    "weight": (("COALESCE(j.material_g, j.material_cm3)", "DESC"),),
    "sliced": (("j.modified_at", "DESC"),),
}
DEFAULT_PRINT_JOB_SORT = "sliced"


def normalize_print_job_sort(sort: str | None) -> str:
    """A print-job sort key reduced to its canonical form. An unknown
    key folds to the default rather than raising - this arrives from a
    query string, and a stale bookmark should show the archive."""
    key = (sort or DEFAULT_PRINT_JOB_SORT).strip()
    descending = key.startswith("-")
    key = key.lstrip("-")
    if key not in _PRINT_JOB_SORTS:
        return DEFAULT_PRINT_JOB_SORT
    return f"-{key}" if descending else key


def print_job_sort_terms(sort: str | None) -> str:
    """The ORDER BY body for a sort key, always ending in `j.id`.

    NULLS LAST on every term, whichever way the column is sorted: a
    third of this archive states no filament type and no weight at all,
    and a column of blanks at the top is not an order anybody asked for.
    The `j.id` tiebreak is what makes the order total, which a list
    fetched a chunk at a time has to be or it repeats and drops rows.
    """
    key = normalize_print_job_sort(sort)
    descending = key.startswith("-")
    key = key.lstrip("-")
    flip = {"ASC": "DESC", "DESC": "ASC"}
    terms = [
        f"{expression} {flip[direction] if descending else direction} NULLS LAST"
        for expression, direction in _PRINT_JOB_SORTS[key]
    ]
    terms.append(f"j.id {'ASC' if descending else 'DESC'}")
    return ", ".join(terms)


def print_job_sort_direction(sort: str | None) -> str:
    """Which way the active column is actually ordered, "asc" or "desc".

    Not the same question as whether the key carries a "-": each column
    has its own natural first click - names ascend, times and dates
    descend - so the prefix means "reversed", and only this knows what
    it was reversed from. The header arrow has to say which way the
    rows really run.
    """
    key = normalize_print_job_sort(sort)
    descending = key.startswith("-")
    base = _PRINT_JOB_SORTS[key.lstrip("-")][0][1]
    if descending:
        base = "ASC" if base == "DESC" else "DESC"
    return base.lower()


def print_job_totals(conn: sqlite3.Connection, *, include_hidden: bool = True) -> sqlite3.Row:
    """What the whole archive adds up to, for the page's one summary
    line. Cheap enough to run unfiltered every time - it is one pass over
    a table with thousands of rows, not the millions `models` has.

    THE TWO MATERIALS ARE COUNTED SEPARATELY, and each in the unit its
    own files actually state. Every FDM job in the real archive states
    grams; only 9 of 263 resin jobs do, because Photon Workshop leaves
    the weight field at zero and only ChituBox fills it - but all 263
    state a volume. Adding a number 3% of the resin rows carry to one
    every FDM row carries would produce a total that is wrong by an
    unknowable amount and looks authoritative.
    """
    where, params = _print_job_filters(None, None, None, include_hidden=include_hidden)
    return conn.execute(
        f"""
        SELECT COUNT(*) AS jobs,
               COALESCE(SUM(print_seconds), 0) AS seconds,
               COALESCE(SUM(CASE WHEN technology = 'fdm' THEN material_g END), 0) AS filament_grams,
               COALESCE(SUM(CASE WHEN technology = 'resin' THEN material_cm3 END), 0) AS resin_ml,
               COALESCE(SUM(material_cost), 0) AS cost
        FROM print_jobs j{where}
        """,
        params,
    ).fetchone()


def print_job_facets(
    conn: sqlite3.Connection,
    column: str,
    *,
    printer: str | None = None,
    filament: str | None = None,
    technology: str | None = None,
    name_terms: Sequence[str] | None = None,
    include_hidden: bool = True,
) -> list[sqlite3.Row]:
    """The values of one column with a count each, for one filter box.

    **Counted inside whatever the OTHER boxes are set to**, and never
    inside its own - which is what makes three boxes combine usefully
    rather than three ways to reach nothing. Choosing Resin leaves the
    printer box offering the two resin machines; if it also filtered on
    itself, choosing one printer would leave that box offering only the
    printer already chosen.

    A caller therefore passes the filters it wants applied and omits the
    one this column answers. It cannot be enforced here - the column
    name and the keyword are different words - so the route names them
    together (webui/routes_prints.py, `_facets`).

    `column` is not interpolated from user input; the caller names it as
    a literal. It is still checked, because a column name reaching SQL
    from anywhere else would be an injection and the check costs
    nothing.
    """
    if column not in ("printer_profile", "filament_type", "technology"):
        raise ValueError(f"not a facetable column: {column}")
    where, params = _print_job_filters(printer, filament, name_terms, technology, include_hidden)
    joiner = " AND " if where else " WHERE "
    return conn.execute(
        f"""
        SELECT j.{column} AS value, COUNT(*) AS n
        FROM print_jobs j{where}{joiner}j.{column} IS NOT NULL
        GROUP BY value ORDER BY n DESC, value
        """,
        params,
    ).fetchall()


def set_print_job_object_link(
    conn: sqlite3.Connection,
    object_id: int,
    *,
    model_id: int | None,
    pack_id: int | None,
    link_state: str,
    confirmed: bool = False,
) -> None:
    """Point one plate object at what it turned out to be.

    Both the linking pass and the person settling an ambiguous one go
    through here, and `confirmed` is the whole difference: without it
    the answer is derived and the next pass may replace it; with it, a
    person answered and no pass may.

    `confirmed=True` with `pack_id=None` is a real and necessary
    combination - "I looked at the candidates and it is none of them" -
    and is exactly what schema 22's second column exists to hold.
    """
    with conn:
        conn.execute(
            """
            UPDATE print_job_objects
            SET model_id = ?, pack_id = ?, link_state = ?, confirmed_at = ?
            WHERE id = ?
            """,
            (model_id, pack_id, link_state, _now_iso() if confirmed else None, object_id),
        )


def list_relinkable_print_job_objects(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every object a re-link may touch: everything a person has NOT
    confirmed, whether it is linked today or not.

    Not "everything with no pack behind it", which is the narrower thing
    it looked like at first and is wrong: a `unique` link was DERIVED
    from a name, and the library moves underneath it. A second pack
    arriving with the same filename has to turn that answer back into a
    question, and a query that only offered unlinked rows could never
    notice. Caught by a test, not by reading.

    A row with a `confirmed_at` is absent by construction - a person
    already answered, and no pass gets to overrule that. Since schema 22
    that includes the person who answered "none of these", which the
    single-column version could not represent at all.
    """
    return conn.execute(
        """
        SELECT o.*, j.path
        FROM print_job_objects o
        JOIN print_jobs j ON j.id = o.print_job_id
        WHERE o.confirmed_at IS NULL
        ORDER BY o.id
        """
    ).fetchall()


def list_ambiguous_print_job_objects(conn: sqlite3.Connection, *, include_hidden: bool = True) -> list[sqlite3.Row]:
    """Every object waiting on a person, newest job first. This is the
    queue the WebUI's chooser works through."""
    shown = "" if include_hidden else f"AND j.id NOT IN ({HIDDEN_PRINTS_SQL})"
    return conn.execute(
        f"""
        SELECT o.*, j.path, j.modified_at
        FROM print_job_objects o
        JOIN print_jobs j ON j.id = o.print_job_id
        WHERE o.link_state = 'ambiguous' {shown}
        ORDER BY j.modified_at DESC, o.id
        """
    ).fetchall()


def candidate_packs_for_object(
    conn: sqlite3.Connection, name: str, *, limit: int = 50
) -> list[sqlite3.Row]:
    """The packs a plate object's name could mean, for the chooser.

    Matched the same way execution/print_links.py matches - final path
    component, case-insensitively - so the list a person is shown is
    exactly the set the linker refused to choose between. Capped,
    because `Base.stl` has 1,272 of them and no chooser is a list of
    1,272 things; the page says when it is showing a subset.

    **Narrowed by the search index first**, as search is. The chooser
    asks this once per ambiguous object on a plate, and it used to read
    and sort every model path in the library each time - 987 ms at the
    target for a name that matches nothing, since nothing let it stop
    early. `models_fts` hands back only the paths containing the name;
    the Python comparison below stays the exact filter. Not a LIKE on
    top: LIKE folds ASCII only, where `.lower()` and the trigram
    tokenizer both fold Unicode, so a LIKE could drop a real match. A
    name under three characters cannot be asked of the index and keeps
    the scan.
    """
    wanted = name.rsplit("/", 1)[-1].lower()
    found: dict[int, sqlite3.Row] = {}
    if len(wanted) >= _FTS_MIN_FRAGMENT:
        rows = conn.execute(
            """
            SELECT m.id AS model_id, m.pack_id, m.relative_path, p.display_name, p.category
            FROM models_fts f
            JOIN models m ON m.id = f.rowid
            JOIN packs p ON p.id = m.pack_id
            WHERE f.models_fts MATCH ?
            ORDER BY p.display_name, m.relative_path
            """,
            ('"' + wanted.replace('"', '""') + '"',),
        )
    else:
        rows = conn.execute(
            """
            SELECT m.id AS model_id, m.pack_id, m.relative_path, p.display_name, p.category
            FROM models m JOIN packs p ON p.id = m.pack_id
            ORDER BY p.display_name, m.relative_path
            """
        )
    for row in rows:
        if row["relative_path"].rsplit("/", 1)[-1].lower() == wanted:
            found.setdefault(row["pack_id"], row)
            if len(found) > limit:
                break
    return list(found.values())[:limit]


# --- print runs (schema 24) -------------------------------------------

#: The run facts one import may change on an existing row. Everything
#: here is Moonraker's to say; `print_job_id`, `link_state` and
#: `confirmed_at` are the linking pass's and a person's, and an import
#: never writes them.
PRINT_RUN_FACTS = ("remote_path", "status", "ended_at", "print_seconds", "filament_mm", "metadata_json")


@dataclass(frozen=True)
class PrintRun:
    """One run as Moonraker reported it, already converted - the shape
    write_print_runs takes. The key is (printer, moonraker_job_id,
    started_at); see the print_runs table for why it is three columns."""

    moonraker_job_id: str
    started_at: str
    remote_path: str
    status: str
    ended_at: str | None
    print_seconds: float | None
    filament_mm: float | None
    metadata_json: str | None


def print_run_facts(conn: sqlite3.Connection, printer_id: int) -> dict[tuple[str, str], tuple]:
    """Every stored run for a printer, keyed as write_print_runs keys it,
    with its PRINT_RUN_FACTS in order - so an import can tell a new run
    from a changed one from an unchanged one without asking per row. Those
    it printed that were assigned to another printer are among them."""
    return {
        (row["moonraker_job_id"], row["started_at"]): tuple(row[f] for f in PRINT_RUN_FACTS)
        for row in conn.execute(
            f"SELECT moonraker_job_id, started_at, {', '.join(PRINT_RUN_FACTS)} FROM print_runs "
            "WHERE printer_id = ? OR printed_on_id = ?",
            (printer_id, printer_id),
        )
    }


def write_print_runs(conn: sqlite3.Connection, printer_id: int, runs: Iterable[PrintRun]) -> None:
    """Insert new runs and refresh the facts of existing ones, in ONE
    transaction: an import interrupted half way through leaves this
    printer's history either as it was or fully updated, never between.

    A new run starts `unmatched` with no print_job_id - the linking pass
    decides the rest, and is the only thing that does. One that was
    assigned to another printer is refreshed where it is, and no second
    one is made.
    """
    columns = ", ".join(PRINT_RUN_FACTS)
    placeholders = ", ".join("?" for _ in PRINT_RUN_FACTS)
    updates = ", ".join(f"{f} = excluded.{f}" for f in PRINT_RUN_FACTS)
    rows = [
        ((printer_id, run.moonraker_job_id, run.started_at), tuple(getattr(run, f) for f in PRINT_RUN_FACTS))
        for run in runs
    ]
    assigned = "printed_on_id = ? AND moonraker_job_id = ? AND started_at = ?"
    with conn:
        conn.executemany(
            f"UPDATE print_runs SET {', '.join(f'{f} = ?' for f in PRINT_RUN_FACTS)} WHERE {assigned}",
            [(*facts, *key) for key, facts in rows],
        )
        conn.executemany(
            f"""
            INSERT INTO print_runs (printer_id, moonraker_job_id, started_at, link_state, {columns})
            SELECT ?, ?, ?, '{UNMATCHED_LINK}', {placeholders}
            WHERE NOT EXISTS (SELECT 1 FROM print_runs WHERE {assigned})
            ON CONFLICT (printer_id, moonraker_job_id, started_at) DO UPDATE SET {updates}
            """,
            [(*key, *facts, *key) for key, facts in rows],
        )


def list_relinkable_print_runs(conn: sqlite3.Connection, printer_id: int | None = None) -> list[sqlite3.Row]:
    """Every run a pass may re-decide - all of them except the ones a
    person answered, of one printer or of every one, including those that
    are off or retired: linking reads the database, not the printer."""
    which, of = ("", ()) if printer_id is None else (" AND printer_id = ?", (printer_id,))
    return conn.execute(
        f"SELECT id, remote_path, print_job_id, link_state FROM print_runs WHERE confirmed_at IS NULL{which}", of
    ).fetchall()


def set_print_run_links(conn: sqlite3.Connection, links: Iterable[tuple[int, int | None, str]]) -> None:
    """Apply (run id, print_job_id, link_state) decisions in one
    transaction. The caller passes only the ones that changed, so a pass
    over an unchanged archive writes nothing at all."""
    with conn:
        conn.executemany(
            "UPDATE print_runs SET print_job_id = ?, link_state = ? WHERE id = ?",
            [(print_job_id, link_state, run_id) for run_id, print_job_id, link_state in links],
        )


def list_fdm_print_job_paths(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """What a run can be linked to. FDM only: a printer running Moonraker
    runs g-code, and a resin job's `.pwmx` could never be its answer."""
    return conn.execute("SELECT id, path FROM print_jobs WHERE technology = 'fdm'").fetchall()


def print_job_paths_under(conn: sqlite3.Connection, root: Path, *, limit: int) -> list[str]:
    """Some of the print files under a folder, for a helper to find that
    folder by (webui/client_folders.py): names in plain English letters
    first, since an accent can be written two ways and a share keeps one,
    then the oldest, which are the least likely to be moved."""
    prefix = str(root).rstrip("/") + "/"
    rows = conn.execute(
        "SELECT path FROM print_jobs WHERE substr(path, 1, length(:prefix)) = :prefix "
        "ORDER BY substr(path, length(:prefix) + 1) GLOB '*[^ -~]*', modified_at, path LIMIT :limit",
        {"prefix": prefix, "limit": limit},
    )
    return [row["path"] for row in rows]


def count_print_runs(conn: sqlite3.Connection, printer_id: int | None = None) -> int:
    if printer_id is None:
        return conn.execute("SELECT COUNT(*) FROM print_runs").fetchone()[0]
    return conn.execute("SELECT COUNT(*) FROM print_runs WHERE printer_id = ?", (printer_id,)).fetchone()[0]


def list_print_runs_for_job(conn: sqlite3.Connection, print_job_id: int) -> list[sqlite3.Row]:
    """Every recorded run of one print-archive file, newest first, with
    its printer's name. A retired printer's are included (architecture.md,
    "A retired printer's prints"): retiring it takes nothing from what it
    printed."""
    return conn.execute(
        """
        SELECT r.*, p.name AS printer_name
        FROM print_runs r JOIN printers p ON p.id = r.printer_id
        WHERE r.print_job_id = ?
        ORDER BY r.started_at DESC
        """,
        (print_job_id,),
    ).fetchall()


@dataclass(frozen=True)
class PickedRuns:
    """Some of one printer's runs: all of them, those that ended as
    `status`, or the ones with these `ids`, as far as they are its."""

    printer_id: int
    status: str | None = None
    ids: tuple[int, ...] | None = None

    def where(self) -> tuple[str, dict]:
        """The condition on `print_runs r`, and the values it names."""
        words, asked = ["r.printer_id = :printer"], {"printer": self.printer_id}
        if self.status is not None:
            words.append("r.status = :status")
            asked["status"] = self.status
        if self.ids is not None:
            words.append("r.id IN (SELECT value FROM json_each(:ids))")
            asked["ids"] = json.dumps(self.ids)
        return " AND ".join(words), asked


def list_printer_runs(
    conn: sqlite3.Connection, picked: PickedRuns, limit: int, *, offset: int = 0
) -> list[sqlite3.Row]:
    """A printer's runs, newest first, each with the archive path of its
    file when it has one (`job_path` is NULL for a run whose file the
    archive does not hold). The id settles two that started at one moment,
    so a page never repeats a run the page before it showed."""
    where, asked = picked.where()
    return conn.execute(
        f"""
        SELECT r.*, j.path AS job_path
        FROM print_runs r LEFT JOIN print_jobs j ON j.id = r.print_job_id
        WHERE {where}
        ORDER BY r.started_at DESC, r.id DESC
        LIMIT :limit OFFSET :offset
        """,
        asked | {"limit": limit, "offset": offset},
    ).fetchall()


def count_picked_runs(conn: sqlite3.Connection, picked: PickedRuns) -> int:
    where, asked = picked.where()
    return conn.execute(f"SELECT COUNT(*) FROM print_runs r WHERE {where}", asked).fetchone()[0]


def count_runs_assigned_away(conn: sqlite3.Connection, printer_id: int) -> int:
    """How many of the runs a printer printed are with another now."""
    return conn.execute("SELECT COUNT(*) FROM print_runs WHERE printed_on_id = ?", (printer_id,)).fetchone()[0]


def _as_shown(conn: sqlite3.Connection, picked: PickedRuns, shown: int) -> bool:
    """Whether the printer is retired still (one in use would have them
    read again) and has as many of them as the admin was shown. In the
    caller's transaction."""
    status = conn.execute("SELECT status FROM printers WHERE id = ?", (picked.printer_id,)).fetchone()
    return status is not None and status[0] == RETIRED and count_picked_runs(conn, picked) == shown


def delete_print_runs(conn: sqlite3.Connection, picked: PickedRuns, *, shown: int) -> bool:
    """Deletes these runs of a retired printer, the records alone. False,
    with nothing deleted, when they are not what was `shown` any more."""
    where, asked = picked.where()
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if not _as_shown(conn, picked, shown):
            return False
        conn.execute(f"DELETE FROM print_runs WHERE id IN (SELECT r.id FROM print_runs r WHERE {where})", asked)
    return True


def assign_print_runs(conn: sqlite3.Connection, picked: PickedRuns, to_printer: int, *, shown: int) -> int | None:
    """Gives these runs of a retired printer to another. Each keeps the
    printer that printed it, the first time it is given away and from then
    on; one that comes back to that printer is its own again. One the other
    printer has already, the same job begun at the same moment, stays where
    it is: one machine listed twice. Returns how many went, or None, with
    nothing changed, when they are not what was `shown` any more."""
    where, asked = picked.where()
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if not _as_shown(conn, picked, shown):
            return None
        return conn.execute(
            f"""
            UPDATE print_runs
            SET printer_id = :to,
                printed_on = CASE WHEN COALESCE(printed_on_id, printer_id) <> :to
                                  THEN COALESCE(printed_on, (SELECT name FROM printers WHERE id = :printer)) END,
                printed_on_id = NULLIF(COALESCE(printed_on_id, printer_id), :to)
            WHERE id IN (SELECT r.id FROM print_runs r WHERE {where}
                           AND NOT EXISTS (SELECT 1 FROM print_runs t
                                           WHERE t.printer_id = :to AND t.moonraker_job_id = r.moonraker_job_id
                                             AND t.started_at = r.started_at))
            """,
            asked | {"to": to_printer},
        ).rowcount


def printer_runs_by_status(conn: sqlite3.Connection, printer_id: int) -> dict[str, int]:
    """How many of a printer's runs ended as what, most first."""
    return {
        row["status"]: row["n"]
        for row in conn.execute(
            "SELECT status, COUNT(*) AS n FROM print_runs WHERE printer_id = ? GROUP BY status ORDER BY n DESC, status",
            (printer_id,),
        )
    }


def list_fdm_print_jobs_named(conn: sqlite3.Connection, basename: str) -> list[sqlite3.Row]:
    """The archive files a live print's file could be - every FDM job whose
    path ends in that name. LIKE only narrows (it is case-insensitive, and
    `_` and `%` in a filename widen it); execution/print_runs.match_print_job
    makes the exact decision, so what reaches it is a superset and nothing
    is lost. One printer's status poll asks this, not the whole archive."""
    return conn.execute(
        "SELECT id, path FROM print_jobs WHERE technology = 'fdm' AND path LIKE ?", (f"%/{basename}",)
    ).fetchall()


def delete_print_jobs_outside(
    conn: sqlite3.Connection,
    kept_paths: Collection[str],
    under_roots: Collection[str],
    *,
    unknown_under: Collection[str] = (),
) -> int:
    """Drop every job that lives UNDER one of `under_roots` and was not
    found this pass, and return how many went.

    Takes what IS there rather than what is not, because that is what a
    walk produces - and because the alternative, deleting per missing
    path, cannot notice a whole archive root that has been unmounted. A
    caller with an empty walk result is asking to empty the table, so it
    has to mean it: see the scanner, which refuses that case rather than
    passing it on.

    **`under_roots` is what keeps re-pointing the archive from erasing
    history.** Without it, changing OMNICHEST_PRINT_ARCHIVE_PATHS from one
    folder to another deletes every job from the old one - including every
    link a person confirmed on it - because none of them turn up in the
    new walk. Seen for real while validating the scanner against a library
    of 1.2 million files: re-pointing the root removed 527 perfectly good
    jobs and said only "their file is gone", which was not true. A pass
    deletes what it LOOKED AT and did not find, and nothing else; a job
    under a root nobody configures any more is simply out of scope.

    **`unknown_under` names folders the walk could not list**. A job
    beneath one was not looked at, so it is unknown rather than gone, and
    it stays - with the links a person confirmed on it, which cascade away
    with the row and which no re-scan can reproduce. Only those folders
    are spared, not the whole pass: one folder that is never readable must
    not stop deleted files elsewhere from ever being pruned.
    """
    kept = set(kept_paths)
    prefixes = tuple(root.rstrip("/") + "/" for root in under_roots)
    unknown = tuple(folder.rstrip("/") + "/" for folder in unknown_under)
    doomed = [
        row["id"]
        for row in conn.execute("SELECT id, path FROM print_jobs")
        if row["path"] not in kept
        and row["path"].startswith(prefixes)
        and not (unknown and row["path"].startswith(unknown))
    ]
    if not doomed:
        return 0
    with conn:
        _forget_print_job_images(conn, doomed)
        conn.executemany("DELETE FROM print_jobs WHERE id = ?", [(job_id,) for job_id in doomed])
    return len(doomed)


def print_jobs_outside(conn: sqlite3.Connection, roots: Collection[str]) -> list[sqlite3.Row]:
    """Every job under none of `roots`, as (id, path, confirmed): what a
    change to the print folders takes off the Prints page. `confirmed`
    counts its objects a person linked to a model by hand, which no reading
    of the file brings back. By path, oldest row first."""
    prefixes = tuple(root.rstrip("/") + "/" for root in roots)
    return [
        row
        for row in conn.execute(
            """
            SELECT j.id, j.path,
                   (SELECT COUNT(*) FROM print_job_objects o
                     WHERE o.print_job_id = j.id AND o.pack_id IS NOT NULL
                       AND o.confirmed_at IS NOT NULL) AS confirmed
            FROM print_jobs j ORDER BY j.id
            """
        )
        if not (prefixes and row["path"].startswith(prefixes))
    ]


def print_paths_under(conn: sqlite3.Connection, root: str) -> list[str]:
    """Where the prints under `root` are recorded, by path: a range on the
    path's index, as handover.prints_follow asks for them."""
    root = root.rstrip("/")
    return [
        row[0]
        for row in conn.execute(
            "SELECT path FROM print_jobs WHERE path >= ? AND path < ? ORDER BY path", (root + "/", root + "0")
        )
    ]


def delete_print_jobs(conn: sqlite3.Connection, print_job_ids: Sequence[int]) -> int:
    """Delete these jobs, with their pictures, and return how many went.
    What hangs on a job goes with it (its objects, filaments and project)
    or lets go of it (a printer's print, a colour template made from it)."""
    if not print_job_ids:
        return 0
    with conn:
        _forget_print_job_images(conn, print_job_ids)
        conn.executemany("DELETE FROM print_jobs WHERE id = ?", [(job_id,) for job_id in print_job_ids])
    return len(print_job_ids)


def record_print_job_preview(conn: sqlite3.Connection, print_job_id: int, data: bytes | None) -> None:
    """The picture a job's file carries, or None for a file that carries
    none, which takes the picture of an earlier slice with it.

    REPLACE, not INSERT OR IGNORE: a re-slice produces a new picture
    of the same job, and the row is keyed by the job rather than by the
    picture. The model-thumbnail twin can ignore a second write because
    a model's geometry does not change under a stable id; a job's file
    does, which is what `modified_at` is for.

    The job's row holds the same moment (`picture_at`), which is how a
    missing picture is known (print_job_is_current)."""
    made = NO_PICTURE if data is None else _now_iso()
    with conn:
        if data is None:
            _forget_print_job_images(conn, [print_job_id])
        else:
            conn.execute(
                """
                INSERT OR REPLACE INTO images.print_job_previews
                    (print_job_id, thumbnail_data, generated_at)
                VALUES (?, ?, ?)
                """,
                (print_job_id, data, made),
            )
        conn.execute("UPDATE print_jobs SET picture_at = ? WHERE id = ?", (made, print_job_id))


def print_job_preview_generated_at(conn: sqlite3.Connection, print_job_id: int) -> str | None:
    """The ETag validator, looked up WITHOUT the bytes - the same split
    get_thumbnail_generated_at exists for. The prints page is a grid of
    these, and on a revalidated load none of them should reach a BLOB
    column at all."""
    row = conn.execute(
        "SELECT generated_at FROM images.print_job_previews WHERE print_job_id = ?",
        (print_job_id,),
    ).fetchone()
    return row["generated_at"] if row else None


def get_print_job_preview(conn: sqlite3.Connection, print_job_id: int) -> bytes | None:
    row = conn.execute(
        "SELECT thumbnail_data FROM images.print_job_previews WHERE print_job_id = ?",
        (print_job_id,),
    ).fetchone()
    return row["thumbnail_data"] if row else None


def _forget_print_job_images(conn: sqlite3.Connection, print_job_ids: Sequence[int]) -> None:
    """The print-job twin of _forget_model_images, and there for exactly
    the same reason: `ON DELETE CASCADE` does not cross an ATTACH, so a
    deleted job would leave its picture behind forever with nothing to
    find it by."""
    if print_job_ids:
        conn.executemany(
            "DELETE FROM images.print_job_previews WHERE print_job_id = ?",
            [(job_id,) for job_id in print_job_ids],
        )


def print_job_filaments(conn: sqlite3.Connection, print_job_id: int) -> list[sqlite3.Row]:
    """Each filament a sliced 3MF's parts used, by its number (schema 93)."""
    return conn.execute(
        "SELECT slot, colour, material, name FROM print_job_filaments WHERE print_job_id = ? ORDER BY slot",
        (print_job_id,),
    ).fetchall()
