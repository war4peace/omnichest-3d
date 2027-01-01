"""The files of a pack that are no models and that its page lists: the
documents a creator puts beside the models, and the files already sliced for
a printer. They have no table of their own. The content index (`pack_files`)
lists every file of every pack, and the end of a name tells its kind
(architecture.md, "Documents and sliced files").
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass

from omnichest3d.constants import PRINT_FILE_EXTS, SLICED_3MF_ENDING
from omnichest3d.library_db.search import FolderChild, children_of, path_filter_sql


@dataclass(frozen=True)
class FileKind:
    """How SQL tells the files of one kind, `m` being the content index."""

    is_one: str
    #: What the list is sorted by before the path.
    first: str = ""


#: Not `.html`: such a page loads pictures from the internet, and may run
#: scripts under the tool's address.
DOCUMENT_EXTS = (".pdf", ".txt", ".md")

#: LIKE takes capitals as small letters, so README.TXT is a document too. The
#: PDFs come first: instructions come as PDFs, and most text files are credits
#: and licenses.
DOCUMENT_FILES = FileKind(
    is_one="(" + " OR ".join(f"m.relative_path LIKE '%{ext}'" for ext in DOCUMENT_EXTS) + ")",
    first="m.relative_path NOT LIKE '%.pdf', ",
)

#: The end of the name from its last dot on, looked up in the list: SQLite has
#: no function for it, and one LIKE for each of so many formats takes twice as
#: long. rtrim cuts the path back to that dot, which is then cut off the path.
#: A Bambu plate ends in two parts, `.gcode.3mf`, and is asked about by itself
#: (content_kinds.counted_ext).
SLICED_FILES = FileKind(
    is_one="(lower(replace(m.relative_path, "
    "rtrim(m.relative_path, replace(m.relative_path, '.', '')), '.')) IN ("
    + ", ".join(f"'.{ext}'" for ext in sorted(PRINT_FILE_EXTS))
    + f") OR m.relative_path LIKE '%{SLICED_3MF_ENDING}')"
)


def count_files_of_kind(
    conn: sqlite3.Connection,
    pack_id: int,
    kind: FileKind,
    name_terms: Sequence[str] | None = None,
    folder: str | None = None,
) -> int:
    """How many of them the pack holds, or the filter leaves (count_models)."""
    conditions, params = path_filter_sql(name_terms, folder)
    return conn.execute(
        f"SELECT COUNT(*) FROM pack_files m WHERE m.pack_id = ? AND {kind.is_one}{conditions}",
        (pack_id, *params),
    ).fetchone()[0]


def list_files_of_kind(
    conn: sqlite3.Connection,
    pack_id: int,
    kind: FileKind,
    name_terms: Sequence[str] | None = None,
    folder: str | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> list[sqlite3.Row]:
    """The pack's files of the kind, or those the filter leaves, by path. A
    path is there once, so the order is total and can be paged."""
    conditions, params = path_filter_sql(name_terms, folder)
    return conn.execute(
        f"SELECT m.relative_path, m.size_bytes FROM pack_files m WHERE m.pack_id = ? AND {kind.is_one}{conditions} "
        f"ORDER BY {kind.first}m.relative_path LIMIT ? OFFSET ?",
        (pack_id, *params, -1 if limit is None else limit, offset),
    ).fetchall()


def folders_of_kind(
    conn: sqlite3.Connection, pack_id: int, kind: FileKind, folder: str | None = None
) -> list[FolderChild]:
    """One level of the folders that hold such files, each with how many."""
    paths = conn.execute(f"SELECT m.relative_path FROM pack_files m WHERE m.pack_id = ? AND {kind.is_one}", (pack_id,))
    return children_of((path for (path,) in paths), folder)[0]


def holds_file(conn: sqlite3.Connection, pack_id: int, relative_path: str) -> bool:
    """Whether the content index lists this file of the pack."""
    return (
        conn.execute(
            "SELECT 1 FROM pack_files WHERE pack_id = ? AND relative_path = ?", (pack_id, relative_path)
        ).fetchone()
        is not None
    )
