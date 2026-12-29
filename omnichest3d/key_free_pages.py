"""The database's pages with no printer's Moonraker key in them, for
Export.

A copy of the database leaves the keys out (library_db.backup_to). Export
writes no copy: it sends the live file's pages as they are
(database_export.py), so the keys are blanked in the pages it sends. A
key is found by SQLite's file format (https://sqlite.org/fileformat2.html)
and not by its text, which a pack's name or a path could hold as well:

- **In a row of `printers`**, spaces are written over the key, as many as
  it has characters, so every length and offset in the page stays true. A
  key of nothing but spaces is one that was left out
  (library_db.moonraker_key_left_out).
- **In a page of `printers` that no row uses**, and in the file's free
  pages, zeros are written: SQLite leaves there what it deleted, and a
  printer's row is written anew each time the printer answers.
"""

from __future__ import annotations

import sqlite3

_INTERIOR, _LEAF = 0x05, 0x0D


def pages_without_keys(conn: sqlite3.Connection) -> dict[int, bytes]:
    """The pages of `main` to send in place of the file's own, by number.
    Run in the read transaction the rest is sent from."""
    return _Pages(conn).blanked()


class _Pages:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        head = self._read(1)
        self._page_size = len(head)
        self._usable = self._page_size - head[20]
        self._free_trunk = _u32(head, 32)
        self._out: dict[int, bytearray] = {}

    def blanked(self) -> dict[int, bytes]:
        root = self._conn.execute(
            "SELECT rootpage FROM main.sqlite_master WHERE type = 'table' AND name = 'printers'"
        ).fetchone()
        columns = [row[1] for row in self._conn.execute("PRAGMA main.table_info(printers)")]
        if root is not None and "moonraker_key" in columns:
            self._column = columns.index("moonraker_key")
            self._tree(root[0])
        out = {number: bytes(page) for number, page in self._out.items()}
        out.update(self._free_pages())
        return out

    def _read(self, number: int) -> bytes:
        return self._conn.execute("SELECT data FROM main.sqlite_dbpage WHERE pgno = ?", (number,)).fetchone()[0]

    def _page(self, number: int) -> bytearray:
        """A page to change, once read the same one each time."""
        if number not in self._out:
            self._out[number] = bytearray(self._read(number))
        return self._out[number]

    def _tree(self, number: int) -> None:
        page = self._page(number)
        kind, cells = page[0], _u16(page, 3)
        if kind not in (_INTERIOR, _LEAF):
            raise ValueError(f"page {number} is of kind {kind}, not a table's")
        pointers = 12 if kind == _INTERIOR else 8
        used = [(0, pointers + 2 * cells), (self._usable, self._page_size)]
        children = [_u32(page, 8)] if kind == _INTERIOR else []
        for cell in range(cells):
            at = _u16(page, pointers + 2 * cell)
            if kind == _INTERIOR:
                children.append(_u32(page, at))
                used.append((at, _varint(page, at + 4)[1]))
            else:
                used.append((at, self._row(page, at)))
        # What SQLite keeps of a free block: where the next is, and its size.
        block = _u16(page, 1)
        while block:
            used.append((block, block + 4))
            block = _u16(page, block)
        end = 0
        for start, stop in sorted(used):
            if start > end:
                page[end:start] = bytes(start - end)
            end = max(end, stop)
        for child in children:
            self._tree(child)

    def _row(self, page: bytearray, at: int) -> int:
        """Blanks the key of the row at `at`; where the row ends."""
        size, start = _varint(page, at)
        _rowid, start = _varint(page, start)
        here = size
        if size > self._usable - 35:
            least = (self._usable - 12) * 32 // 255 - 23
            here = least + (size - least) % (self._usable - 4)
            here = here if here <= self._usable - 35 else least
        #: Where the row's bytes are, in order: (page, from, to).
        pieces = [(page, start, start + here)]
        stop = start + here
        if here < size:
            further, stop, left = _u32(page, stop), stop + 4, size - here
            while further and left:
                overflow = self._page(further)
                held = min(left, self._usable - 4)
                pieces.append((overflow, 4, 4 + held))
                overflow[4 + held :] = bytes(self._page_size - 4 - held)
                further, left = _u32(overflow, 0), left - held
        span = self._key(page, start)
        if span is not None:
            passed = 0
            for piece, begin, finish in pieces:
                first, last = max(span[0], passed), min(span[1], passed + finish - begin)
                if first < last:
                    piece[begin + first - passed : begin + last - passed] = b" " * (last - first)
                passed += finish - begin
        return max(stop, at + 4)  # SQLite gives no cell fewer than 4 bytes

    def _key(self, page: bytearray, start: int) -> tuple[int, int] | None:
        """Where in its row the key is, if the row has one: from the
        row's header, which says each column's kind and length."""
        length, at = _varint(page, start)
        offset = length
        column = 0
        while at < start + length:
            kind, at = _varint(page, at)
            held = (kind - 12) // 2 if kind >= 12 else (0, 1, 2, 3, 4, 6, 8, 8, 0, 0, 0, 0)[kind]
            if column == self._column:
                return (offset, offset + held) if kind >= 12 else None
            offset += held
            column += 1
        return None  # a row from before the column

    def _free_pages(self) -> dict[int, bytes]:
        nothing, out, trunk = bytes(self._page_size), {}, self._free_trunk
        while trunk and trunk not in out:
            page = bytearray(self._read(trunk))
            count = min(_u32(page, 4), self._usable // 4 - 2)
            listed = 8 + 4 * count
            out.update((_u32(page, 8 + 4 * n), nothing) for n in range(count))
            page[listed:] = bytes(self._page_size - listed)
            out[trunk] = bytes(page)
            trunk = _u32(page, 0)
        return out


def _u16(page: bytes | bytearray, at: int) -> int:
    return int.from_bytes(page[at : at + 2], "big")


def _u32(page: bytes | bytearray, at: int) -> int:
    return int.from_bytes(page[at : at + 4], "big")


def _varint(page: bytes | bytearray, at: int) -> tuple[int, int]:
    """SQLite's number of one to nine bytes at `at`, and where it ends."""
    value = 0
    for n in range(8):
        byte = page[at + n]
        value = value << 7 | byte & 0x7F
        if byte < 0x80:
            return value, at + n + 1
    return value << 8 | page[at + 8], at + 9
