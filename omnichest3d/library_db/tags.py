"""Tags: the database-only half of the categorization design
(architecture.md, "Categorization" and "Print technology,
printed status, marks").

**A category is a place and a tag is a label.** A pack sits in exactly
one category, which is its folder, and carries any number of tags, which
are never translated into a path and move nothing. Everything here
writes rows; nothing here touches a file.

**A viewer never destroys shared data, and that is the one rule this
module exists to make true.** A viewer's "remove" writes a row to
`pack_tag_hidden` - a suppression, visible to that viewer alone - even
for a tag they added themselves, so no disagreement can be settled by
deleting somebody else's work. `remove_tag_from_packs` and `delete_tag`
are the admin-only counterparts that really do remove.

The rename rule is the same principle: `viewer_may_rename` is true only
while a tag is still its author's alone, because a name is ONE shared
row and renaming it reaches every pack and every account that sees it.
A fatfinger is its author's to fix; a word the household has started
using is everybody's.
"""

from __future__ import annotations

import sqlite3
import unicodedata
from collections.abc import Iterable, Sequence

from omnichest3d.library_db.common import _chunked, _now_iso


#: The longest tag name, in characters. A tag is never a folder, so it
#: is not bound by library_moves.MAX_COMPONENT_BYTES the way a category
#: is; this cap is about what reads as a chip rather than about what a
#: filesystem will take.
TAG_NAME_MAX = 64

#: Three placeholders per pack in the writes below (the id, plus the two
#: constants each carries), so the chunk size that keeps every statement
#: here under SQLite's parameter ceiling is a third of the usual one.
_MAX_IDS_PER_WRITE = 300

#: `tags.kind` still allows 'category' and nothing writes it - a pack
#: has one category and it is the folder (architecture.md). Every insert
#: here passes this, so the vestige cannot be written by accident.
TAG_KIND = "tag"


class TagRefused(Exception):
    """A name this module will not store, with the reason a person
    should read. Raised rather than silently corrected: a tag is typed
    by a human and the fix belongs in their hands, not in a guess."""


def normalize_tag_name(name: str) -> str:
    """The one place a typed tag name becomes a stored one.

    NFC so that two visually identical names cannot be two rows, and
    whitespace collapsed so `  Star   Wars ` and `Star Wars` are the
    same tag. Case is NOT touched: `tags.name` is COLLATE NOCASE, so the
    database already treats them as one, and the capitals a person typed
    are the ones they meant to see.

    One function, every caller - the pack page, the dock and anything
    later - because two normalisers that disagree is how a vocabulary
    grows four spellings of the same word.
    """
    cleaned = " ".join(unicodedata.normalize("NFC", name or "").split())
    if not cleaned:
        raise TagRefused("a tag needs a name")
    if len(cleaned) > TAG_NAME_MAX:
        raise TagRefused(f"a tag name is at most {TAG_NAME_MAX} characters")
    return cleaned


def split_typed_tags(text: str, known: Iterable[str] = ()) -> list[str]:
    """The tags one tag box's text names: a comma between two means two
    ("Dragon, Knight, Statue" is three tags, with one trip to the box).
    Each is trimmed, empties go, and a name given twice counts once,
    compared the way the database compares them: case-insensitively,
    whitespace collapsed.

    **A name that already exists is never split.** Commas are real in this
    vocabulary's neighbourhood - three of one library's category folders
    are "Chalices, Goblets, Glasses", "Lamps, Lanterns" and "Vases, Pots,
    Planters, Bowls, Boxes" - so when the WHOLE text is a tag that `known`
    holds, it is that tag, picked from the box's list, and not four new
    ones. Returns the pieces as typed; each still goes through
    normalize_tag_name on its way in.
    """
    whole = (text or "").strip()
    if not whole:
        return []

    def key(name: str) -> str:
        return " ".join(unicodedata.normalize("NFC", name).split()).casefold()

    if "," not in whole or key(whole) in {key(name) for name in known}:
        return [whole]
    names: list[str] = []
    seen: set[str] = set()
    for piece in whole.split(","):
        piece = piece.strip()
        if piece and key(piece) not in seen:
            seen.add(key(piece))
            names.append(piece)
    return names


def get_or_create_tag(conn: sqlite3.Connection, name: str, *, user_id: int | None) -> int:
    """The id of the tag called `name`, minting it if nobody has yet.

    `user_id` is recorded as the MINTER, and only on a row this call
    actually creates: it decides who may rename the tag later, and
    typing a name somebody else invented does not make it yours.

    Not INSERT-then-SELECT and not SELECT-then-INSERT: ON CONFLICT DO
    NOTHING followed by the read is the shape that is right whichever
    way the race went, and the read is case-insensitive because the
    column is.
    """
    cleaned = normalize_tag_name(name)
    conn.execute(
        "INSERT INTO tags (kind, name, created_by, created_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(kind, name) DO NOTHING",
        (TAG_KIND, cleaned, user_id, _now_iso()),
    )
    row = conn.execute("SELECT id FROM tags WHERE kind = ? AND name = ?", (TAG_KIND, cleaned)).fetchone()
    return row[0]


def tags_for_pack(conn: sqlite3.Connection, pack_id: int, *, user_id: int | None) -> list[sqlite3.Row]:
    """Every tag on one pack, each carrying whether THIS reader has
    hidden it.

    Hidden ones come back rather than being filtered out, because the
    page has to draw the ghost chip that restores them - a suppression
    nobody can see is one nobody can undo. The caller splits the list;
    the query stays one read.
    """
    return conn.execute(
        """
        SELECT t.id, t.name, pt.created_by, u.display_name AS author,
               EXISTS (
                   SELECT 1 FROM pack_tag_hidden h
                   WHERE h.user_id = ? AND h.pack_id = pt.pack_id AND h.tag_id = t.id
               ) AS hidden
        FROM pack_tags pt
        JOIN tags t ON t.id = pt.tag_id
        LEFT JOIN users u ON u.id = pt.created_by
        WHERE pt.pack_id = ?
        ORDER BY t.name COLLATE NOCASE
        """,
        (user_id, pack_id),
    ).fetchall()


def tags_for_packs(
    conn: sqlite3.Connection, pack_ids: Sequence[int], *, user_id: int | None
) -> dict[int, list[str]]:
    """The visible tag names of many packs at once, `{pack_id: [name]}`.

    One query per chunk rather than one per pack: the list page draws 24
    cards and the target library is 11,768 packs, so the shape that asks
    per row is the shape that cannot be used there at all. Hidden tags
    are left out here - this feeds display, not the ghost chip.
    """
    ids = list(dict.fromkeys(pack_ids))
    found: dict[int, list[str]] = {}
    for chunk in _chunked(ids):
        placeholders = ",".join("?" * len(chunk))
        rows = conn.execute(
            f"""
            SELECT pt.pack_id, t.name
            FROM pack_tags pt
            JOIN tags t ON t.id = pt.tag_id
            WHERE pt.pack_id IN ({placeholders})
              AND NOT EXISTS (
                  SELECT 1 FROM pack_tag_hidden h
                  WHERE h.user_id = ? AND h.pack_id = pt.pack_id AND h.tag_id = t.id
              )
            ORDER BY t.name COLLATE NOCASE
            """,
            [*chunk, user_id],
        )
        for pack_id, name in rows:
            found.setdefault(pack_id, []).append(name)
    return found


def add_tag_to_packs(
    conn: sqlite3.Connection, pack_ids: Sequence[int], name: str, *, user_id: int | None
) -> tuple[int, int]:
    """Attach a tag to a selection, returning `(tag_id, packs newly
    tagged)`.

    Adding a tag this reader had HIDDEN clears their suppression rather
    than inserting a second row - the two are one gesture from the
    reader's side ("I want to see this on this pack"), and leaving the
    suppression would make the add appear to do nothing.

    Ids that name no pack are dropped, for the reason set_pack_hidden
    drops them: a selection lives in the browser and outlives the packs
    in it.
    """
    with conn:
        return attach_tag(conn, pack_ids, name, user_id=user_id)


def attach_tag(
    conn: sqlite3.Connection, pack_ids: Sequence[int], name: str, *, user_id: int | None
) -> tuple[int, int]:
    """add_tag_to_packs inside a transaction its caller has open: a tag
    that comes with a pack's move is written with it, or not at all."""
    ids = list(dict.fromkeys(pack_ids))
    if not ids:
        return (0, 0)
    added = 0
    tag_id = get_or_create_tag(conn, name, user_id=user_id)
    for chunk in _chunked(ids, _MAX_IDS_PER_WRITE):
        placeholders = ",".join("?" * len(chunk))
        live = [
            row[0] for row in conn.execute(f"SELECT id FROM packs WHERE id IN ({placeholders})", chunk)
        ]
        if not live:
            continue
        marks = ",".join("?" * len(live))
        added += conn.execute(
            f"INSERT OR IGNORE INTO pack_tags (pack_id, tag_id, created_by, created_at) "
            f"SELECT id, ?, ?, ? FROM packs WHERE id IN ({marks})",
            [tag_id, user_id, _now_iso(), *live],
        ).rowcount
        conn.execute(
            f"DELETE FROM pack_tag_hidden WHERE user_id = ? AND tag_id = ? AND pack_id IN ({marks})",
            [user_id, tag_id, *live],
        )
    return (tag_id, added)


def hide_tag_for_user(
    conn: sqlite3.Connection, user_id: int, pack_ids: Sequence[int], tag_id: int
) -> int:
    """What a viewer's "remove" does: hide this tag on these packs, for
    this viewer, leaving the shared rows exactly as they were.

    Only for a tag actually on the pack - a suppression for a tag that
    is not there would sit forever, and would hide it if somebody
    attached it later, which is a decision this reader never made.
    """
    ids = list(dict.fromkeys(pack_ids))
    if not ids:
        return 0
    hidden = 0
    with conn:
        for chunk in _chunked(ids, _MAX_IDS_PER_WRITE):
            placeholders = ",".join("?" * len(chunk))
            hidden += conn.execute(
                f"INSERT OR IGNORE INTO pack_tag_hidden (user_id, pack_id, tag_id, hidden_at) "
                f"SELECT ?, pack_id, tag_id, ? FROM pack_tags "
                f"WHERE tag_id = ? AND pack_id IN ({placeholders})",
                [user_id, _now_iso(), tag_id, *chunk],
            ).rowcount
    return hidden


def unhide_tag_for_user(
    conn: sqlite3.Connection, user_id: int, tag_id: int, pack_ids: Sequence[int] | None = None
) -> int:
    """Undo a suppression: on the named packs, or - with `pack_ids` left
    out - on every pack this reader has hidden this tag on, which is
    what the Tags page's restore does."""
    with conn:
        if pack_ids is None:
            return conn.execute(
                "DELETE FROM pack_tag_hidden WHERE user_id = ? AND tag_id = ?", (user_id, tag_id)
            ).rowcount
        ids = list(dict.fromkeys(pack_ids))
        if not ids:
            return 0
        restored = 0
        for chunk in _chunked(ids, _MAX_IDS_PER_WRITE):
            placeholders = ",".join("?" * len(chunk))
            restored += conn.execute(
                f"DELETE FROM pack_tag_hidden "
                f"WHERE user_id = ? AND tag_id = ? AND pack_id IN ({placeholders})",
                [user_id, tag_id, *chunk],
            ).rowcount
        return restored


def remove_tag_from_packs(conn: sqlite3.Connection, pack_ids: Sequence[int], tag_id: int) -> int:
    """Take a tag off a selection for EVERYBODY. Admin only - a viewer's
    remove is hide_tag_for_user.

    Every suppression of that tag on those packs goes with it: a
    suppression describes an attachment that exists, so leaving one
    behind would silently hide the tag from that reader if somebody
    attached it again later.
    """
    ids = list(dict.fromkeys(pack_ids))
    if not ids:
        return 0
    removed = 0
    with conn:
        for chunk in _chunked(ids, _MAX_IDS_PER_WRITE):
            placeholders = ",".join("?" * len(chunk))
            removed += conn.execute(
                f"DELETE FROM pack_tags WHERE tag_id = ? AND pack_id IN ({placeholders})",
                [tag_id, *chunk],
            ).rowcount
            conn.execute(
                f"DELETE FROM pack_tag_hidden WHERE tag_id = ? AND pack_id IN ({placeholders})",
                [tag_id, *chunk],
            )
    return removed


def get_tag(conn: sqlite3.Connection, tag_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT id, name, created_by, created_at FROM tags WHERE id = ?", (tag_id,)).fetchone()


def list_tags(conn: sqlite3.Connection, *, user_id: int | None = None) -> list[sqlite3.Row]:
    """The whole vocabulary, with what the Tags page needs to decide
    what this reader may do to each row.

    `pack_count` counts the SHARED attachments, not this reader's view of
    them: it is how big a rename or a delete would be, which is the
    question the page is really asking. `mine` is whether this reader
    minted the name and `shared` whether anybody else has attached it -
    together they are viewer_may_rename, computed once here rather than
    per row in a template.
    """
    return conn.execute(
        """
        SELECT t.id, t.name, t.created_by, t.created_at,
               u.display_name AS author,
               (SELECT COUNT(*) FROM pack_tags pt WHERE pt.tag_id = t.id) AS pack_count,
               (t.created_by IS NOT NULL AND t.created_by = ?) AS mine,
               EXISTS (
                   SELECT 1 FROM pack_tags pt
                   WHERE pt.tag_id = t.id AND (pt.created_by IS NULL OR pt.created_by <> ?)
               ) AS shared
        FROM tags t
        LEFT JOIN users u ON u.id = t.created_by
        WHERE t.kind = ?
        ORDER BY t.name COLLATE NOCASE
        """,
        (user_id, user_id, TAG_KIND),
    ).fetchall()


def tag_names(conn: sqlite3.Connection) -> list[str]:
    """Just the vocabulary, for the `<datalist>` a tag box offers.

    Not list_tags: that one computes a pack count and two ownership
    tests per row for the Tags page, and the pack page draws this on
    every load and needs none of it.
    """
    return [row[0] for row in conn.execute(
        "SELECT name FROM tags WHERE kind = ? ORDER BY name COLLATE NOCASE", (TAG_KIND,)
    )]


def viewer_may_rename(conn: sqlite3.Connection, tag_id: int, user_id: int) -> bool:
    """Whether a VIEWER may rename this tag: they minted it, and nobody
    else has attached it to anything.

    An attachment with no author (one whose account has been deleted)
    counts as somebody else's, which is the conservative reading - a
    rename reaches every pack, and "I do not know who put this here" is
    not a reason to let one account rewrite it for everybody.
    """
    row = conn.execute(
        """
        SELECT t.created_by = ? AND NOT EXISTS (
            SELECT 1 FROM pack_tags pt
            WHERE pt.tag_id = t.id AND (pt.created_by IS NULL OR pt.created_by <> ?)
        )
        FROM tags t WHERE t.id = ?
        """,
        (user_id, user_id, tag_id),
    ).fetchone()
    return bool(row and row[0])


def adopt_tag(conn: sqlite3.Connection, tag_id: int, user_id: int) -> int:
    """Gives an unowned tag an owner, and returns how many per-pack rows
    went with it.

    A tag survives the account that invented it: `tags.created_by` and
    `pack_tags.created_by` are both ON DELETE SET NULL, so deleting an
    account leaves the vocabulary standing and unowned. This is how it
    gets an owner again.

    BOTH updates, not just the first, and that is the whole point.
    Ownership of the NAME is not what grants a rename - viewer_may_rename
    also requires that nobody else's attachment exists, and an unowned
    attachment counts as somebody else's. Handing over the name alone
    would therefore hand over nothing a viewer could use.

    `created_by IS NULL` on the first update is what makes this an
    adoption rather than a seizure: a tag with a live owner is not
    available, and saying so is a refusal rather than a 0 - a tag
    nobody ever attached also moves 0 rows, and those two are not the
    same answer. On the second it is what keeps a genuinely shared tag
    shared: rows a LIVE account added stay theirs.

    Unowned rows cannot be attributed to the account that left them -
    SET NULL is how they survived, so by the time anybody adopts, "their
    rows" is not a thing the database can still express. Every unowned
    row for the tag goes, which is the only honest reading of the state
    that is actually there.
    """
    with conn:
        claimed = conn.execute(
            "UPDATE tags SET created_by = ? WHERE id = ? AND created_by IS NULL AND kind = ?",
            (user_id, tag_id, TAG_KIND),
        ).rowcount
        if not claimed:
            raise TagRefused("that tag already has an owner")
        return conn.execute(
            "UPDATE pack_tags SET created_by = ? WHERE tag_id = ? AND created_by IS NULL",
            (user_id, tag_id),
        ).rowcount


def rename_tag(conn: sqlite3.Connection, tag_id: int, name: str) -> int:
    """Rename a tag, returning the id that survives - which is not
    always the one passed in.

    **Renaming onto a name that already exists is a MERGE, not an
    error.** `tags` is UNIQUE on `(kind, name)`, so the alternative is
    refusing the one rename a vocabulary most needs: `Wahrammer 40K` ->
    `Warhammer 40K` when the correct spelling is already there. The
    packs come across, the empty row goes, and the surviving id is
    returned so a caller can follow it.

    A case-only rename is a legitimate edit and must not be read as a
    collision: `tags.name` is COLLATE NOCASE, so `canon` -> `Canon` finds
    ITSELF as the existing row. Renaming a pack needed the same
    carve-out, for the same reason.
    """
    cleaned = normalize_tag_name(name)
    with conn:
        existing = conn.execute(
            "SELECT id FROM tags WHERE kind = ? AND name = ?", (TAG_KIND, cleaned)
        ).fetchone()
        if existing is None:
            conn.execute("UPDATE tags SET name = ? WHERE id = ?", (cleaned, tag_id))
            return tag_id
        if existing[0] == tag_id:
            # Same row - a case-only edit. UPDATE it anyway: the stored
            # capitals are what every chip draws.
            conn.execute("UPDATE tags SET name = ? WHERE id = ?", (cleaned, tag_id))
            return tag_id
        _merge_into(conn, tag_id, existing[0])
        return existing[0]


def merge_tags(conn: sqlite3.Connection, loser_id: int, winner_id: int) -> int:
    """Fold one tag into another, returning how many packs gained the
    winner. The loser's row is deleted."""
    if loser_id == winner_id:
        return 0
    with conn:
        return _merge_into(conn, loser_id, winner_id)


def _merge_into(conn: sqlite3.Connection, loser_id: int, winner_id: int) -> int:
    """The body of a merge, inside the caller's transaction.

    INSERT OR IGNORE and then delete, rather than UPDATE: a pack
    carrying both tags already would collide on the primary key, and
    that pack is exactly the case a merge is for. The suppressions move
    the same way - a reader who hid the misspelling keeps it hidden
    under the name it merged into, because they hid the thing, not the
    spelling.
    """
    moved = conn.execute(
        "INSERT OR IGNORE INTO pack_tags (pack_id, tag_id, created_by, created_at) "
        "SELECT pack_id, ?, created_by, created_at FROM pack_tags WHERE tag_id = ?",
        (winner_id, loser_id),
    ).rowcount
    conn.execute(
        "INSERT OR IGNORE INTO pack_tag_hidden (user_id, pack_id, tag_id, hidden_at) "
        "SELECT user_id, pack_id, ?, hidden_at FROM pack_tag_hidden WHERE tag_id = ?",
        (winner_id, loser_id),
    )
    # The loser's own pack_tags and pack_tag_hidden rows go with it,
    # through the ON DELETE CASCADE both carry.
    conn.execute("DELETE FROM tags WHERE id = ?", (loser_id,))
    return moved


def delete_tag(conn: sqlite3.Connection, tag_id: int) -> int:
    """Remove a tag from the library entirely, returning how many packs
    carried it. Admin only, and the WebUI asks first whenever that count
    is not zero.

    Nothing prunes a tag automatically - a vocabulary that empties itself
    cannot be reversed, and the same reasoning already keeps an emptied
    `hidden_categories` row. This is the deliberate opposite of that.
    """
    with conn:
        carried = conn.execute("SELECT COUNT(*) FROM pack_tags WHERE tag_id = ?", (tag_id,)).fetchone()[0]
        conn.execute("DELETE FROM tags WHERE id = ?", (tag_id,))
    return carried


def hidden_tags_for_user(conn: sqlite3.Connection, user_id: int) -> list[sqlite3.Row]:
    """Everything this reader has hidden, newest first, as
    `(tag_id, name, packs)` - one row per tag rather than per pack,
    because the restore is per tag and a list of 300 identical names is
    not a list.
    """
    return conn.execute(
        """
        SELECT t.id, t.name, COUNT(*) AS packs, MAX(h.hidden_at) AS last_hidden_at
        FROM pack_tag_hidden h
        JOIN tags t ON t.id = h.tag_id
        WHERE h.user_id = ?
        GROUP BY t.id, t.name
        ORDER BY last_hidden_at DESC
        """,
        (user_id,),
    ).fetchall()
