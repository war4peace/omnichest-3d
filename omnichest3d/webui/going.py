"""What goes before it goes: a pack about to be deleted, as every list that
shows one draws it - its picture, its name and category, its models and their
size, and what goes with it: its tags, how many people marked it or one of its
models, what is set on its models, the print jobs that lose their link and
those recorded inside it. The delete pop-ups and the clean-up steps that
delete a pack read it; partials/deletion_macros.html draws it.

And where a pack's or a folder's picture is found, for every admin page
that shows something going or staying: the Junk, Mac leftovers and
Archives steps, the two Duplicates steps, Move to category's pop-up."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from urllib.parse import urlencode

from omnichest3d import library_db
from omnichest3d.constants import COVER_IMAGE_EXTS
from omnichest3d.webui.http_cache import versioned


def picture_in(conn: sqlite3.Connection, pack_id: int, folder: str = "", *, size: str = "full") -> str | None:
    """A picture of what `folder` of a pack holds ("" for the whole
    pack), for a pop-up to show: the first image in it the index knows,
    drawn by the cover picker's route at `size` ("thumb" for a list's
    row). The index holds none of the tool's own previews
    (content_index.is_indexed_content), and an archive's `_img_` pictures
    are the author's, as the cover rules count them. Or else the
    thumbnail of its first model not found corrupted; or None. With
    picture_of, the one place the admin pages (Junk, Duplicates, Move to
    category) address a picture: a thumbnail or a cover carries the
    moment it was drawn, `?v=`, as every page's does; a candidate's own
    route validates by the file's mtime and size."""
    start, end = (folder + "/", folder + "0") if folder else ("", "￿")
    rows = conn.execute(
        "SELECT relative_path FROM pack_files WHERE pack_id = ? AND relative_path >= ? AND relative_path < ? "
        "ORDER BY relative_path",
        (pack_id, start, end),
    )
    for (path,) in rows:
        if path.rsplit("/", 1)[-1].rsplit(".", 1)[-1].lower() in COVER_IMAGE_EXTS:
            return f"/packs/{pack_id}/cover/candidate?{urlencode({'path': path, 'size': size})}"
    # Not a corrupted model's: its picture is its sound part, which shows
    # it as sound.
    model = conn.execute(
        "SELECT m.id, t.generated_at FROM models m JOIN images.thumbnails t ON t.model_id = m.id "
        "WHERE m.pack_id = ? AND m.relative_path >= ? AND m.relative_path < ? "
        f"AND {library_db.not_corrupted_sql('t.model_id')} ORDER BY m.relative_path LIMIT 1",
        (pack_id, start, end),
    ).fetchone()
    return versioned(f"/thumbnails/{model[0]}", model[1]) if model else None


def picture_of(conn: sqlite3.Connection, pack_id: int, *, size: str = "full") -> str | None:
    """A pack's own picture: its cover when one is drawn, or else what
    picture_in finds in it, at `size`."""
    drawn = library_db.get_pack_cover_generated_at(conn, pack_id)
    if drawn is not None:
        return versioned(f"/packs/{pack_id}/cover", drawn)
    return picture_in(conn, pack_id, size=size)


@dataclass(frozen=True)
class Going:
    """A pack about to be deleted, and what goes with it. The counts carry
    `library_db.pack_deletion_summary`'s column names, so the macros that
    draw a summary draw this too."""

    pack_id: int
    name: str
    category: str | None
    #: Its picture's address (picture_of), or None.
    picture: str | None
    #: Every tag on it, by name: the delete takes every one.
    tags: tuple[str, ...]
    model_count: int
    model_bytes: int
    #: How many people marked it or one of its models.
    favorited_by: int
    wishlisted_by: int
    #: How many of its models carry a printed status, a printer, a turn,
    #: a print technology.
    printed: int
    with_printer: int
    turned: int
    with_technology: int
    #: Colour templates its models have.
    colour_templates: int
    #: Print jobs that lose their link to it.
    print_jobs: int
    #: Print jobs recorded inside its folder, which the next print scan
    #: forgets with their links.
    prints_inside: int

    @property
    def anything_with_it(self) -> bool:
        return bool(
            self.tags
            or self.favorited_by
            or self.wishlisted_by
            or self.printed
            or self.with_printer
            or self.turned
            or self.with_technology
            or self.colour_templates
            or self.print_jobs
            or self.prints_inside
        )


def packs(conn: sqlite3.Connection, pack_ids: Sequence[int], *, size: str = "full") -> dict[int, Going]:
    """Each of these packs that has a row, as it would go: one
    pack_deletion_summary per pack, the one definition of what goes with a
    pack; every tag of all of them in one read (no reader, so none is
    hidden); its picture at `size`."""
    ids = list(dict.fromkeys(pack_ids))
    tags = library_db.tags_for_packs(conn, ids, user_id=None)
    found: dict[int, Going] = {}
    for pack_id in ids:
        row = library_db.get_pack(conn, pack_id)
        if row is None:
            continue
        summary = library_db.pack_deletion_summary(conn, [pack_id])
        found[pack_id] = Going(
            pack_id=pack_id,
            name=row["display_name"],
            category=row["category"],
            picture=picture_of(conn, pack_id, size=size),
            tags=tuple(tags.get(pack_id, ())),
            model_count=summary["model_count"],
            model_bytes=summary["model_bytes"],
            favorited_by=summary["favorited_by"],
            wishlisted_by=summary["wishlisted_by"],
            printed=summary["printed"],
            with_printer=summary["with_printer"],
            turned=summary["turned"],
            with_technology=summary["with_technology"],
            colour_templates=summary["colour_templates"],
            print_jobs=summary["print_jobs"],
            prints_inside=summary["prints_inside"],
        )
    return found
