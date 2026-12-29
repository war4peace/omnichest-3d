"""The author's pictures: which `_img_` files a pack's archive carried
in, and so are not this tool's to draw over. Apart from packs.py, which
writes the rows these read, so that the handover's turn
(handover.give_turn) can ask whether a preview is the author's without
the two importing each other.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable

from omnichest3d import previews_folder


def record_pack_original_images(conn: sqlite3.Connection, pack_id: int, relative_paths: Iterable[str]) -> None:
    """Which `_img_` files this pack's ARCHIVE carried in, as paths
    relative to the pack folder.

    Written once, by the runner, from what the extracted unit held
    before the runner put anything of its own there. Replaces rather
    than appends, for the reason record_pack_missing_files does: the
    list describes one intake, and a re-extraction's answer is the only
    true one. A download added to a pack, and an archive the Archives
    step opens into one, write the union of what the pack has and what
    they brought.
    """
    with conn:
        conn.execute("DELETE FROM pack_original_images WHERE pack_id = ?", (pack_id,))
        conn.executemany(
            "INSERT INTO pack_original_images (pack_id, relative_path) VALUES (?, ?)",
            [(pack_id, relative_path) for relative_path in sorted(set(relative_paths))],
        )


def pack_original_images(conn: sqlite3.Connection, pack_id: int) -> set[str]:
    """The set to ask "did the archive bring this?" with. Empty for a
    pack that never passed through intake, which is what makes those
    packs behave exactly as they did before this existed."""
    return {
        row[0]
        for row in conn.execute(
            "SELECT relative_path FROM pack_original_images WHERE pack_id = ?", (pack_id,)
        )
    }


def preview_is_authors(conn: sqlite3.Connection, pack_id: int, relative_path: str) -> bool:
    """Whether the full-size preview beside a model - `_img_/<stem>.jpg`,
    or `.png`, since an author's picture can be one, or the whole name's
    for a model whose preview is named by it (schema 72) - is one the
    ARCHIVE carried in, and so not this tool's to write over. False for
    every model of a pack that never passed through intake, as
    pack_original_images is empty for those."""
    originals = pack_original_images(conn, pack_id)
    if not originals:
        return False
    row = conn.execute(
        "SELECT preview_by_name FROM models WHERE pack_id = ? AND relative_path = ?", (pack_id, relative_path)
    ).fetchone()
    by_name = bool(row[0]) if row is not None else False
    return any(preview in originals for preview in previews_folder.previews_of(relative_path, by_name))
