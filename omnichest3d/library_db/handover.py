"""What a person made about a pack or a model, and where it goes when the
pack or the model goes or moves (architecture.md, "What users added"): one
rule for each fact, which every mover calls.

What a person makes, and what it is keyed on:

- **on a pack**: its tags, each with who put it there and when
  (`pack_tags`); the tags a viewer hid on it (`pack_tag_hidden`); a
  favourite or wishlist mark (`user_marks`); a print linked to the pack
  as a whole (`print_job_objects`, no model);
- **on a model**: a printed status, a printer, a turn, a print technology
  (`models`); a mark; a print linked to it, which names its pack too; a
  colour template (`colour_templates`, schema 92), which goes to a twin as a
  mark does, and keeps its folder when there is none;
- **at a path**: a print recorded there (`print_jobs.path`).

A model that moves keeps its id, and with it what is set on it: only
the pack its print links name has to follow it (links_follow). A pack
that goes while its content lives on in other packs gives them what a
person made on it (pack_goes); a folder made a pack takes its host's
tags, when the person moving it keeps them (tags_follow). A model that
goes while another holds its bytes - a copy deleted - gives that twin
what is set on it, or keeps its folder when it cannot (to_twins, give).
A print recorded at a path follows its file (prints_follow).

What a person did, in words, is read here too, for what keeps a copy
and what a page says passes: to a model (did_to_model), in a folder
(did_in), in a whole pack (did_to_pack).

A pack made from others, merged from several or split out of one, is hidden
when any of them was (hidden_from), by its own mark or by its category's, and
one that leaves a hidden category keeps hidden by a mark of its own. A pack's
chosen cover, its name and its print technology are each mover's own decision
about the row it writes, not facts handed over. A model's print technology,
set on the pack page, is a fact on the model, and follows it as its printer
does.

Every function works inside the caller's transaction and never commits:
a mover's rows move as one, or not at all (merge_packs: "a half-merged
library has no honest state").
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from omnichest3d.library_db.images import _forget_model_images
from omnichest3d.library_db.originals import preview_is_authors


@dataclass(frozen=True)
class By:
    """Tags given are attached by `user_id` at the moment `at`: the act of
    a person, as a merge attaches them and Move to category those it
    keeps. `user_id` None where there is no acting account."""

    user_id: int | None
    at: str


#: Tags given keep who put each there, and when: the Duplicates page's
#: pairs and the reading carrying a folder moved out of its pack by
#: hand.
AS_PUT: Literal["as put"] = "as put"

Tags = By | Literal["as put"]


@dataclass
class Given:
    """What pack_goes gave."""

    tags: int = 0
    marks: int = 0
    #: One person's same mark on two packs given to one: it holds it once.
    marks_dropped: int = 0
    #: Prints linked to a pack that went, now linked to the one its facts went to.
    links: int = 0
    #: Prints linked to a pack whose facts went to several: let go.
    links_let_go: int = 0


def hidden_among(conn: sqlite3.Connection, pack_ids: Sequence[int], to: str | None) -> list[int]:
    """Which of `pack_ids` are hidden from viewers and would not be by
    their place in the category `to`: by a mark of their own, or by the
    mark of the category they leave, where `to` has none. In `to`, a
    hidden category, the category's mark goes on hiding them, and they
    are shown again with it.

    `to` None asks the packs' own marks alone: for what a run puts in
    `_UNSORTED` on its way to a pack set's category, where it was never
    filed."""
    ids = list(pack_ids)
    if not ids:
        return []
    by_category = (
        "" if to is None
        else " OR (EXISTS (SELECT 1 FROM hidden_categories hc WHERE hc.name = p.category)"
        " AND NOT EXISTS (SELECT 1 FROM hidden_categories hc WHERE hc.name = ?))"
    )
    return [
        row[0]
        for row in conn.execute(
            f"SELECT p.id FROM packs p WHERE p.id IN ({', '.join('?' * len(ids))}) AND (p.hidden = 1{by_category})",
            [*ids, *([] if to is None else [to])],
        )
    ]


def hidden_from(conn: sqlite3.Connection, pack_ids: Sequence[int], to: str | None) -> bool:
    """Whether a pack in the category `to` made from `pack_ids` - merged
    from several, a folder split out of one, or one moved - is hidden:
    when any of them was, so that nothing an admin hid is shown by a
    merge, a split or a move."""
    return bool(hidden_among(conn, pack_ids, to))


def prints_follow(conn: sqlite3.Connection, old: str | None, new: str) -> int:
    """Every print recorded at `old`, or below it, recorded where it is
    now, `new` - absolute paths: a library, a pack's folder, or a file or
    folder in it. Returns how many followed.

    `config.print_archive_paths` defaults to the libraries, so a `.gcode`
    in a pack is a print, with its links to models and the printer runs
    that printed it. A print left at a path where its file no longer is
    would be dropped by the next print-archive scan as one whose file is
    gone - links and all - and its file recorded again as a new one. Every
    mover of a pack's files calls this: a print kept in a pack moves with
    it, as its models do.

    A print already recorded at a new path gives way to the one moving
    there, which holds the history (OR REPLACE): its file is the one that
    moved. Not to_twins', which gives a deleted copy's print to the copy
    of its file only where that copy has none. A range on the path's
    index, not substr: a name holding `_` or `%` is no pattern, and the
    table is not read whole."""
    if old is None or old == new:
        return 0
    start, end = old + "/", old + "0"
    return conn.execute(
        "UPDATE OR REPLACE print_jobs SET path = ? || substr(path, ?) WHERE path = ? OR (path >= ? AND path < ?)",
        (new, len(old) + 1, old, start, end),
    ).rowcount


def links_follow(conn: sqlite3.Connection, from_id: int, to_id: int) -> int:
    """A print linked to a model that moved from pack `from_id` to pack
    `to_id` names `to_id`, the pack the model is in now: a folder made a
    pack of its own, or carried into another. Its model kept its id, so
    its link to the model holds. Returns how many."""
    return conn.execute(
        "UPDATE print_job_objects SET pack_id = ? WHERE pack_id = ? "
        "AND model_id IN (SELECT id FROM models WHERE pack_id = ?)",
        (to_id, from_id, to_id),
    ).rowcount


def tags_follow(conn: sqlite3.Connection, from_id: int, to_id: int, *, tags: Tags) -> int:
    """Pack `from_id`'s tags given to pack `to_id` as well, attached as
    `tags` says, and a tag a viewer hid on it hidden for them there unless
    `to_id` held that tag already: a folder made a pack takes its host's,
    which keeps them (Move to category, the reading). Returns how many
    tags were given."""
    return _give_tags(conn, [from_id], to_id, tags)


def pack_goes(
    conn: sqlite3.Connection,
    gone: Sequence[int],
    to: Sequence[int],
    *,
    tags: Tags | None,
) -> Given:
    """The packs `gone` go while their content lives on in the packs `to`,
    and each pack of `to` is given what a person made on them, before
    their rows go:

    - their tags, attached as `tags` says, or none for None - Move to
      category's emptied host, whose tags its move gave or cleared as the
      admin chose; a tag a viewer hid on one of them stays hidden for that
      viewer unless the pack it goes to held the tag before this call;
    - their marks, one person's same mark once (`marks_dropped` counts the
      rest);
    - every print still linked to one of them - to the pack alone, as a
      person may answer on the Prints page; a model's went with its model
      - now linked to the one pack of `to`, with its state and its
      confirmation; with several, let go and counted: a link names one
      pack, and choosing one of them would be a guess.

    The merge (its packs to the merged one), the pairs (a pack to the pack
    holding its files, or to each holding one of its folders) and Move to
    category's emptied host (to every pack that moved out of it)."""
    given = Given()
    for to_id in to:
        if tags is not None:
            given.tags += _give_tags(conn, gone, to_id, tags)
        for from_id in gone:
            offered = conn.execute("SELECT COUNT(*) FROM user_marks WHERE pack_id = ?", (from_id,)).fetchone()[0]
            # OR IGNORE against idx_user_marks_pack, UNIQUE on (user_id,
            # kind, pack_id): four packs becoming one can offer the same
            # person the same favourite four times.
            taken = conn.execute(
                "INSERT OR IGNORE INTO user_marks (user_id, kind, pack_id, created_at) "
                "SELECT user_id, kind, ?, created_at FROM user_marks WHERE pack_id = ?",
                (to_id, from_id),
            ).rowcount
            given.marks += taken
            given.marks_dropped += offered - taken
    for from_id in gone:
        if len(to) == 1:
            # Its pack's row would void it (print_job_objects_unlinked), a
            # person's confirmation with it. A model's link keeps its model:
            # the model moved with the pack, or went to its twin.
            given.links += conn.execute(
                "UPDATE print_job_objects SET pack_id = ? WHERE pack_id = ?", (to[0], from_id)
            ).rowcount
        else:
            given.links_let_go += conn.execute(
                "SELECT COUNT(*) FROM print_job_objects WHERE pack_id = ?", (from_id,)
            ).fetchone()[0]
    return given


def linked_to(conn: sqlite3.Connection, pack_id: int) -> int:
    """How many prints are linked to a pack as a whole, with no model: what
    pack_goes gives with a pack that goes."""
    return conn.execute(
        "SELECT COUNT(*) FROM print_job_objects WHERE pack_id = ? AND model_id IS NULL", (pack_id,)
    ).fetchone()[0]


def _give_tags(conn: sqlite3.Connection, gone: Sequence[int], to_id: int, tags: Tags) -> int:
    """The tags of the packs `gone` given to `to_id`. The hidden ones
    first, against the tags `to_id` holds before any is given: a pack new
    to them takes every one (the merge, a folder made a pack), one that
    showed a viewer the tag already keeps showing it (the pairs). Only a
    tag on the pack is ever hidden there (tags.hide_tag_for_user)."""
    for from_id in gone:
        conn.execute(
            "INSERT OR IGNORE INTO pack_tag_hidden (user_id, pack_id, tag_id, hidden_at) "
            "SELECT h.user_id, ?, h.tag_id, h.hidden_at FROM pack_tag_hidden h WHERE h.pack_id = ? "
            "AND EXISTS (SELECT 1 FROM pack_tags g WHERE g.pack_id = h.pack_id AND g.tag_id = h.tag_id) "
            "AND NOT EXISTS (SELECT 1 FROM pack_tags t WHERE t.pack_id = ? AND t.tag_id = h.tag_id)",
            (to_id, from_id, to_id),
        )
    given = 0
    for from_id in gone:
        if isinstance(tags, By):
            given += conn.execute(
                "INSERT OR IGNORE INTO pack_tags (pack_id, tag_id, created_by, created_at) "
                "SELECT ?, tag_id, ?, ? FROM pack_tags WHERE pack_id = ?",
                (to_id, tags.user_id, tags.at, from_id),
            ).rowcount
        else:
            given += conn.execute(
                "INSERT OR IGNORE INTO pack_tags (pack_id, tag_id, created_by, created_at) "
                "SELECT ?, tag_id, created_by, created_at FROM pack_tags WHERE pack_id = ?",
                (to_id, from_id),
            ).rowcount
    return given


# --- what a person did, in words ----------------------------------------------------


def _in_folder(folder: str) -> tuple[str, tuple]:
    """The condition picking a folder's rows of a pack, and its arguments
    after the pack's id: a range the (pack_id, relative_path) index
    answers, or the whole pack for ""."""
    if not folder:
        return "pack_id = ?", ()
    return "pack_id = ? AND relative_path >= ? AND relative_path < ?", (folder + "/", folder + "0")


def chosen_cover_in(conn: sqlite3.Connection, pack_id: int, folder: str) -> bool:
    """Whether an admin chose the pack's cover - its picture or its video -
    from inside `folder` ("" anywhere in the pack)."""
    cover = conn.execute(
        "SELECT relative_path, video_path FROM pack_covers WHERE pack_id = ? AND source = 'admin'", (pack_id,)
    ).fetchone()
    start = folder + "/" if folder else ""
    return cover is not None and any(path and path.startswith(start) for path in cover)


#: Why a side with an admin's chosen cover stays: the one thing a person
#: did that cannot pass to the other side.
COVER_KEEPS = "deleting it would lose this pack's chosen cover"


#: What a person sets on a model, in words, and the query that finds it on
#: the models `{models}` names.
ON_MODELS = (
    ("a printed status", "SELECT 1 FROM models WHERE id IN ({models}) AND printed_status <> 'none'"),
    ("a printer", "SELECT 1 FROM models WHERE id IN ({models}) AND printer_id IS NOT NULL"),
    ("a turn", "SELECT 1 FROM models WHERE id IN ({models}) AND orientation IS NOT NULL"),
    ("a print technology", "SELECT 1 FROM models WHERE id IN ({models}) AND print_technology IS NOT NULL"),
    ("a mark", "SELECT 1 FROM user_marks WHERE model_id IN ({models})"),
    ("a print", "SELECT 1 FROM print_job_objects WHERE model_id IN ({models})"),
    ("a color template", "SELECT 1 FROM colour_templates WHERE model_id IN ({models})"),
)


def did_to_model(conn: sqlite3.Connection, model_id: int) -> str:
    """What a person did to a model, in words - a printed status, a
    printer, a turn, a print technology, a mark, a print, a colour
    template - or "": what a
    removal or a rename that would drop its row never loses (the Junk
    step, the wrong extensions)."""
    return ", ".join(
        what for what, query in ON_MODELS if conn.execute(query.format(models="?") + " LIMIT 1", (model_id,)).fetchone()
    )


def did_in(conn: sqlite3.Connection, pack_id: int, pack_dir: str | Path, folder: str) -> str:
    """What a person did to a folder's models ("" the whole pack), or its
    prints, in words, or "" for nothing. The bytes are elsewhere; these
    are not, so they pass there before it goes (to_twins). Move to
    category asks it of a folder that is a copy of another pack, the
    Duplicates page of one that is a copy of another place in its own
    (execution/duplicates.py) or of another pack, and of a whole pack
    that is one (execution/duplicate_pairs.py)."""
    where, args = _in_folder(folder)
    models = f"SELECT id FROM models WHERE {where}"
    did = [
        what
        for what, query in ON_MODELS
        if conn.execute(query.format(models=models) + " LIMIT 1", (pack_id, *args)).fetchone()
    ]
    if prints_in(conn, pack_dir, folder, limit=1):
        did.append("a print recorded in it")
    if chosen_cover_in(conn, pack_id, folder):
        did.append("this pack's chosen cover")
    return ", ".join(did)


def did_to_pack(conn: sqlite3.Connection, pack: sqlite3.Row) -> str:
    """What a person did in a whole pack, in words, or "": to its models
    and prints (did_in), a print linked to the pack itself, its marks and
    its tags - what the Duplicates page's pairs keep a pack for, or give
    to the pack that stays."""
    did = did_in(conn, pack["id"], pack["stl_out_path"], "").split(", ")
    # A print linked to the pack alone is one too.
    if "a print" not in did and linked_to(conn, pack["id"]):
        did.append("a print")
    if "a mark" not in did and conn.execute(
        "SELECT 1 FROM user_marks WHERE pack_id = ? LIMIT 1", (pack["id"],)
    ).fetchone():
        did.append("a mark")
    if conn.execute("SELECT 1 FROM pack_tags WHERE pack_id = ? LIMIT 1", (pack["id"],)).fetchone():
        did.append("a tag")
    return ", ".join(part for part in did if part)


def prints_in(conn: sqlite3.Connection, pack_dir: str | Path, folder: str, limit: int = -1) -> list[sqlite3.Row]:
    """The print jobs recorded in a folder of a pack ("" the whole pack)."""
    inside = f"{pack_dir}/{folder}/" if folder else f"{pack_dir}/"
    return conn.execute(
        "SELECT id, path FROM print_jobs WHERE substr(path, 1, ?) = ? ORDER BY path LIMIT ?",
        (len(inside), inside, limit),
    ).fetchall()


# --- a model that goes, to the model holding its bytes ---------------------------------

#: What a person sets on a model - its column, its name, and its value
#: when nobody has: the model holding the same bytes takes it where it
#: holds that.
MODEL_VALUES = (
    ("printed_status", "printed status", "none"),
    ("printer_id", "printer", None),
    ("orientation", "turn", None),
    ("print_technology", "print technology", None),
)


@dataclass(frozen=True)
class Handover:
    """What a person did in a folder of a pack ("" the whole pack) that is a copy of another
    place, and how it passes there before the folder goes. A printed status, a printer, a
    turn and a print technology go to the model there holding the same bytes - its twin -
    where it holds none; a mark goes to the twin, or to the pack when no model there holds
    the bytes; a print's link to a model goes to the twin, and so does a colour template,
    which holds picks for the same colours; a print recorded in the folder moves to the copy
    of its file there. What cannot pass keeps the folder (`keeps`): the pack's chosen cover,
    a twin already holding another value - another printer, another turn - and a value no
    model there can take. Not asked, and taken as the reading that loses nothing."""

    #: What a person did in it, in words, or "".
    did: str = ""
    #: Why it stays, each in words: empty when everything passes.
    keeps: tuple[str, ...] = ()
    #: (twin model, column, value).
    values: tuple[tuple[int, str, object], ...] = ()
    #: (user_marks id, twin model or None for the pack that holds the folder's files).
    marks: tuple[tuple[int, int | None], ...] = ()
    #: (print_job_objects id, twin model).
    links: tuple[tuple[int, int], ...] = ()
    #: (print_jobs id, the path of the copy of its file).
    prints: tuple[tuple[int, str], ...] = ()
    #: (colour_templates id, twin model).
    templates: tuple[tuple[int, int], ...] = ()

    @property
    def kept(self) -> str:
        """Why it stays, in words, or "" when everything passes."""
        return "; ".join(self.keeps)


def _listed(nouns: Iterable[str]) -> str:
    words = list(nouns)
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


def to_twins(
    conn: sqlite3.Connection,
    pack_id: int,
    pack_dir: str | Path,
    folder: str,
    holder_id: int,
    holder_dir: str | Path,
    prefer: str = "",
) -> Handover:
    """How what a person did in `folder` of pack `pack_id` ("" the whole
    pack) passes to pack `holder_id`, which holds every file of it - the
    pack itself, for a copy inside one pack, where the folder's own files
    are no twin. A twin is the first model of the holder holding the same
    bytes, those inside its folder `prefer` first, then by path."""
    did = did_in(conn, pack_id, pack_dir, folder)
    if not did:
        return Handover()
    keeps: list[str] = []
    if chosen_cover_in(conn, pack_id, folder):
        keeps.append(COVER_KEEPS)
    own = folder + "/" if holder_id == pack_id else None
    lead = prefer + "/" if prefer else ""

    def first(rows: list[sqlite3.Row]) -> sqlite3.Row | None:
        rows = [row for row in rows if own is None or not row["relative_path"].startswith(own)]
        return min(
            rows, key=lambda row: (not row["relative_path"].startswith(lead), row["relative_path"]), default=None
        )

    def twin_of(sha256: bytes | None) -> sqlite3.Row | None:
        if sha256 is None:
            return None
        return first(
            conn.execute(
                "SELECT m.id, m.relative_path, m.printed_status, m.printer_id, m.orientation, m.print_technology "
                "FROM models m "
                "JOIN pack_files f ON f.pack_id = m.pack_id AND f.relative_path = m.relative_path "
                "WHERE f.pack_id = ? AND f.sha256 = ?",
                (holder_id, sha256),
            ).fetchall()
        )

    where, args = _in_folder(folder)
    done = conn.execute(
        "SELECT m.id, m.printed_status, m.printer_id, m.orientation, m.print_technology, f.sha256 FROM models m "
        "LEFT JOIN pack_files f ON f.pack_id = m.pack_id AND f.relative_path = m.relative_path "
        f"WHERE m.id IN (SELECT id FROM models WHERE {where}) AND (m.printed_status <> 'none' "
        "OR m.printer_id IS NOT NULL OR m.orientation IS NOT NULL OR m.print_technology IS NOT NULL "
        "OR EXISTS (SELECT 1 FROM user_marks u WHERE u.model_id = m.id) "
        "OR EXISTS (SELECT 1 FROM print_job_objects o WHERE o.model_id = m.id) "
        "OR EXISTS (SELECT 1 FROM colour_templates c WHERE c.model_id = m.id)) ORDER BY m.relative_path",
        (pack_id, *args),
    ).fetchall()
    planned: dict[tuple[int, str], object] = {}
    values: list[tuple[int, str, object]] = []
    marks: list[tuple[int, int | None]] = []
    links: list[tuple[int, int]] = []
    templates: list[tuple[int, int]] = []
    differ: dict[str, None] = {}
    homeless: dict[str, None] = {}
    for model in done:
        twin = twin_of(model["sha256"])
        for column, noun, unset in MODEL_VALUES:
            mine = model[column]
            if mine == unset:
                continue
            if twin is None:
                homeless[noun] = None
                continue
            theirs = planned.get((twin["id"], column), twin[column])
            if theirs == mine:
                continue
            if theirs != unset:
                differ[noun] = None
                continue
            planned[(twin["id"], column)] = mine
            values.append((twin["id"], column, mine))
        for (mark_id,) in conn.execute("SELECT id FROM user_marks WHERE model_id = ?", (model["id"],)):
            marks.append((mark_id, twin["id"] if twin is not None else None))
        for (link_id,) in conn.execute("SELECT id FROM print_job_objects WHERE model_id = ?", (model["id"],)):
            if twin is None:
                homeless["print"] = None
            else:
                links.append((link_id, twin["id"]))
        for (template_id,) in conn.execute("SELECT id FROM colour_templates WHERE model_id = ?", (model["id"],)):
            if twin is None:
                homeless["color template"] = None
            else:
                templates.append((template_id, twin["id"]))
    if differ:
        keeps.append(f"the same model holds a different {_listed(differ)} on each side")
    if homeless:
        keeps.append(f"no other model holding the same file can take its {_listed(homeless)}")
    prints, why = _prints_handed(conn, pack_id, pack_dir, folder, holder_id, holder_dir, first)
    keeps.extend(why)
    return Handover(did, tuple(keeps), tuple(values), tuple(marks), tuple(links), tuple(prints), tuple(templates))


def _prints_handed(
    conn: sqlite3.Connection,
    pack_id: int,
    pack_dir: str | Path,
    folder: str,
    holder_id: int,
    holder_dir: str | Path,
    first: Callable[[list[sqlite3.Row]], sqlite3.Row | None],
) -> tuple[list[tuple[int, str]], list[str]]:
    """Each print recorded in the folder, moved to the copy of its file in
    the holder: (print_jobs id, that path), and why any cannot be. A copy
    already recorded on its own - every print file in a library is, when
    the print archive reads the library - takes nothing: the two rows say
    the same of the same bytes, unless a person linked the one that goes
    to a model, or a printer's run to it."""
    moved: list[tuple[int, str]] = []
    why: dict[str, None] = {}
    taken: set[str] = set()
    root = f"{pack_dir}/"
    for job in prints_in(conn, pack_dir, folder):
        row = conn.execute(
            "SELECT sha256 FROM pack_files WHERE pack_id = ? AND relative_path = ?",
            (pack_id, job["path"][len(root):]),
        ).fetchone()
        copy = None
        if row is not None:
            copy = first(
                conn.execute(
                    "SELECT relative_path FROM pack_files WHERE pack_id = ? AND sha256 = ?", (holder_id, row[0])
                ).fetchall()
            )
        if copy is None:
            why["a print file recorded in it has no copy to take its record"] = None
            continue
        path = f"{holder_dir}/{copy['relative_path']}"
        if path not in taken and not conn.execute("SELECT 1 FROM print_jobs WHERE path = ?", (path,)).fetchone():
            taken.add(path)
            moved.append((job["id"], path))
        elif conn.execute(
            "SELECT 1 FROM print_job_objects WHERE print_job_id = ? AND confirmed_at IS NOT NULL "
            "UNION ALL SELECT 1 FROM print_runs WHERE print_job_id = ? LIMIT 1",
            (job["id"], job["id"]),
        ).fetchone():
            why["a print of the same file is recorded on each side"] = None
    return moved, list(why)


def give(conn: sqlite3.Connection, handed: Handover, holder_id: int) -> None:
    """A handover made, in one transaction, before the folder goes: each
    value only where the twin still holds none, a turn with the twin's
    pictures let go so they are drawn turned (give_turn)."""
    with conn:
        for model_id, column, value in handed.values:
            if column == "orientation":
                give_turn(conn, model_id, str(value))
            elif column == "printed_status":
                conn.execute(
                    "UPDATE models SET printed_status = ? WHERE id = ? AND printed_status = 'none'", (value, model_id)
                )
            elif column == "print_technology":
                conn.execute(
                    "UPDATE models SET print_technology = ? WHERE id = ? AND print_technology IS NULL",
                    (value, model_id),
                )
            else:
                conn.execute("UPDATE models SET printer_id = ? WHERE id = ? AND printer_id IS NULL", (value, model_id))
        for mark_id, twin in handed.marks:
            if twin is None:
                conn.execute(
                    "INSERT OR IGNORE INTO user_marks (user_id, kind, pack_id, created_at) "
                    "SELECT user_id, kind, ?, created_at FROM user_marks WHERE id = ?",
                    (holder_id, mark_id),
                )
            else:
                conn.execute(
                    "INSERT OR IGNORE INTO user_marks (user_id, kind, model_id, created_at) "
                    "SELECT user_id, kind, ?, created_at FROM user_marks WHERE id = ?",
                    (twin, mark_id),
                )
        for link_id, twin in handed.links:
            conn.execute(
                "UPDATE print_job_objects SET model_id = ?, pack_id = ? WHERE id = ?", (twin, holder_id, link_id)
            )
        for template_id, twin in handed.templates:
            conn.execute("UPDATE colour_templates SET model_id = ? WHERE id = ?", (twin, template_id))
        for job_id, path in handed.prints:
            conn.execute(
                "UPDATE print_jobs SET path = ? WHERE id = ? AND NOT EXISTS (SELECT 1 FROM print_jobs WHERE path = ?)",
                (path, job_id, path),
            )


def give_turn(conn: sqlite3.Connection, model_id: int, code: str) -> None:
    """A turn given to a model by the model holding the same bytes, before
    that one went, in the caller's transaction: set, and the pictures
    drawn without it let go, as model_file_changed lets a changed file's
    go - the next backfill draws the model turned, over the full-size
    preview this tool drew (never the archive's)."""
    row = conn.execute("SELECT pack_id, relative_path FROM models WHERE id = ?", (model_id,)).fetchone()
    if row is None:
        return
    _forget_model_images(conn, [model_id])
    conn.execute(
        "UPDATE models SET orientation = ?, preview_owed = 0, preview_stale = ? WHERE id = ? AND orientation IS NULL",
        (code, int(not preview_is_authors(conn, row[0], row[1])), model_id),
    )
