"""The documents of a pack: the files a creator puts beside the models for
people to read. They have no table of their own. The content index
(`pack_files`) lists every file of every pack, and a document is told by the
end of its name (architecture.md, "Documents").
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence

from omnichest3d.library_db.search import FolderChild, children_of, path_filter_sql

#: What the pack page shows as a document. Not `.html`: such a page loads
#: pictures from the internet, and may run scripts under the tool's address.
DOCUMENT_EXTS = (".pdf", ".txt", ".md")

#: LIKE takes capitals as small letters, so README.TXT is a document too.
_IS_DOCUMENT = "(" + " OR ".join(f"m.relative_path LIKE '%{ext}'" for ext in DOCUMENT_EXTS) + ")"


def count_documents(
    conn: sqlite3.Connection, pack_id: int, name_terms: Sequence[str] | None = None, folder: str | None = None
) -> int:
    """How many documents the pack holds, or the filter leaves (count_models)."""
    conditions, params = path_filter_sql(name_terms, folder)
    return conn.execute(
        f"SELECT COUNT(*) FROM pack_files m WHERE m.pack_id = ? AND {_IS_DOCUMENT}{conditions}",
        (pack_id, *params),
    ).fetchone()[0]


def list_documents(
    conn: sqlite3.Connection,
    pack_id: int,
    name_terms: Sequence[str] | None = None,
    folder: str | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> list[sqlite3.Row]:
    """The pack's documents, or those the filter leaves, by path, the PDFs
    first: instructions come as PDFs, and most text files are credits and
    licenses. A path is there once, so the order is total and can be paged."""
    conditions, params = path_filter_sql(name_terms, folder)
    return conn.execute(
        f"SELECT m.relative_path, m.size_bytes FROM pack_files m WHERE m.pack_id = ? AND {_IS_DOCUMENT}{conditions} "
        "ORDER BY m.relative_path NOT LIKE '%.pdf', m.relative_path LIMIT ? OFFSET ?",
        (pack_id, *params, -1 if limit is None else limit, offset),
    ).fetchall()


def document_folders(conn: sqlite3.Connection, pack_id: int, folder: str | None = None) -> list[FolderChild]:
    """One level of the folders that hold documents, each with how many."""
    paths = conn.execute(
        f"SELECT m.relative_path FROM pack_files m WHERE m.pack_id = ? AND {_IS_DOCUMENT}", (pack_id,)
    )
    return children_of((path for (path,) in paths), folder)[0]


def holds_file(conn: sqlite3.Connection, pack_id: int, relative_path: str) -> bool:
    """Whether the content index lists this file of the pack."""
    return (
        conn.execute(
            "SELECT 1 FROM pack_files WHERE pack_id = ? AND relative_path = ?", (pack_id, relative_path)
        ).fetchone()
        is not None
    )
