"""The tabs of the pack page beside its models: the documents, and the files
already sliced for a printer (architecture.md, "Documents and sliced files").
Both are one list, with other files in it.

Such a file has no id of its own: the content index names it by its path, and
Read again writes the index anew. So its address holds a `key`, taken from its
path. The path itself never comes from the browser, and the key stays the same
as long as the file keeps its place.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import quote

from omnichest3d import content_kinds, library_db
from omnichest3d.report.render import format_size_short

#: Rows in one chunk of a list, as many as of the models.
PAGE_SIZE = 200

#: The most files one ZIP of a selection holds, as of models.
MAX_ZIP = 200


@dataclass(frozen=True)
class PackFile:
    """One row of a list."""

    #: The tab's name in addresses.
    tab: str
    pack_id: int
    #: From the pack's folder, as every path on the pack page.
    path: str
    size_bytes: int

    @property
    def key(self) -> str:
        return hashlib.sha256(self.path.encode("utf-8", "surrogateescape")).hexdigest()[:16]

    @property
    def name(self) -> str:
        return PurePosixPath(self.path).name

    @property
    def kind(self) -> str:
        """The format, in the box where a model has its picture: GCODE for a
        Bambu plate too, whose name ends in `.gcode.3mf`."""
        return content_kinds.counted_ext(self.name).upper()

    @property
    def size(self) -> str:
        return format_size_short(self.size_bytes)

    @property
    def is_document(self) -> bool:
        """Only a document can be shown in the browser."""
        return self.tab == DOCUMENTS.name

    @property
    def is_pdf(self) -> bool:
        """A PDF is shown by the browser, in a tab of its own; the other
        documents in a pop-up over the list."""
        return self.kind == "PDF"

    @property
    def address(self) -> str:
        return f"/packs/{self.pack_id}/{self.tab}/{self.key}"

    @property
    def view_url(self) -> str:
        """Ends in the file's name, which a browser puts on the tab of a PDF."""
        return f"{self.address}/view/{quote(self.name, safe='', errors='surrogateescape')}"

    @property
    def download_url(self) -> str:
        return f"{self.address}/download"

    def picture_url(self, number: int) -> str:
        return f"{self.address}/picture/{number}"


@dataclass(frozen=True)
class FileTab:
    """One tab. It is there only for a pack that holds such files."""

    #: In the pack page's address, where the Models tab has none, and in the
    #: addresses of its files.
    name: str
    label: str
    #: Its files, in a sentence.
    what: str
    kind: library_db.FileKind

    def listed(self, pack_id: int, rows: Iterable[sqlite3.Row]) -> list[PackFile]:
        return [PackFile(self.name, pack_id, row["relative_path"], row["size_bytes"]) for row in rows]

    def with_keys(self, conn: sqlite3.Connection, pack_id: int, keys: Collection[str]) -> list[PackFile]:
        """The pack's files that have these keys, in the list's order. A key of
        a file that was moved or deleted since names none."""
        rows = library_db.list_files_of_kind(conn, pack_id, self.kind)
        return [each for each in self.listed(pack_id, rows) if each.key in keys]


DOCUMENTS = FileTab("documents", "Documents", "documents", library_db.DOCUMENT_FILES)
SLICED = FileTab("sliced", "Sliced files", "sliced files", library_db.SLICED_FILES)

#: In the page's order, after Models.
FILE_TABS = (DOCUMENTS, SLICED)
