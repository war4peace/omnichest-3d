"""The libraries one library is made of.

"A library" is one share of models; the WebUI shows several as one. This is the
one module that says what they are: which are configured, which library a pack
is in, and whether one is there at all. Its rows are library_db's
(`library_folders`, schema 40).

**Configured in OMNICHEST_STL_OUT_PATH**, several separated by "|"
(Config.library_paths). `sync` keeps the rows in step with it wherever a Config
and a connection meet: the WebUI's startup, every command, and the passes that
need a library's id. **An admin adds their own** (`add`, on the Libraries
page's wizard); the two are a union, and a path the variable names is the
variable's, which the page cannot remove.

**A library is never deleted.** One the variable stops naming is set
aside, and its packs keep their rows and their library. Named again, it
comes back as it was.

**Every writer writes into the pack's own library, and asks it first**.
`library_of` is the pack's library, and `refusal` whether that library may be
written now: what its share was found to be, and, when it is read-only, not
there or set aside, the one sentence a writer gives. Read-only libraries are
browse-only.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from omnichest3d import library_db, settings, share_address
from omnichest3d.config import Config

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LibraryFolder:
    id: int
    #: As configured, never resolved - as packs.stl_out_path is stored.
    path: Path
    #: The last path component until an admin renames it.
    label: str
    #: library_db.ORIGIN_ENVIRONMENT or ORIGIN_PAGE.
    origin: str
    #: What state() last found, and when it first found it missing.
    read_only: bool
    unavailable_since: str | None
    set_aside_at: str | None
    added_at: str
    #: The admin who added it on the page; None for the variable's.
    added_by: int | None = None
    #: When an admin held its thumbnails, and who (schema 42): the backfill
    #: passes over a held library until it is released. None when it is not
    #: held.
    thumbnails_held_at: str | None = None
    thumbnails_held_by: int | None = None
    #: When an admin last started its thumbnails (schema 60): the backfill
    #: renders one library at a time, in the order they were started. None
    #: when never started.
    thumbnails_started_at: str | None = None
    #: When an admin forgot it, and who (schema 43): every row it held was
    #: taken out of the database, and nothing but its own import walks it
    #: again.
    forgotten_at: str | None = None
    forgotten_by: int | None = None
    #: Its first reading waits for an admin's review (schema 44): its packs
    #: are hidden from viewers, its thumbnails wait, and only its own
    #: import walks it.
    in_review: bool = False
    #: The naming rules an admin left switched on for renaming its packs,
    #: as stored: a JSON list, or None for the defaults (schema 47).
    #: planning/pack_renames.py reads it (rules_of).
    name_rules: str | None = None
    #: What counts as junk in it, as stored (schema 52): the kinds switched
    #: on, a JSON list or None for the defaults; and what happens to a pack
    #: holding no model, or None for the default. execution/junk.py reads both
    #: (kinds_of, modelless_of).
    junk_rules: str | None = None
    modelless_packs: str | None = None
    #: The share it is on, as computers with a helper open it,
    #: smb://server/share (schema 78); None until an admin sets it, and
    #: the helpers are then told the one the server works out.
    #: share_address.py says what it may be.
    share_address: str | None = None


def _folder(row: Any) -> LibraryFolder:
    return LibraryFolder(
        id=row["id"],
        path=Path(row["path"]),
        label=row["label"],
        origin=row["origin"],
        read_only=bool(row["read_only"]),
        unavailable_since=row["unavailable_since"],
        set_aside_at=row["set_aside_at"],
        added_at=row["added_at"],
        added_by=row["added_by"],
        thumbnails_held_at=row["thumbnails_held_at"],
        thumbnails_held_by=row["thumbnails_held_by"],
        thumbnails_started_at=row["thumbnails_started_at"],
        forgotten_at=row["forgotten_at"],
        forgotten_by=row["forgotten_by"],
        in_review=bool(row["in_review"]),
        name_rules=row["name_rules"],
        junk_rules=row["junk_rules"],
        modelless_packs=row["modelless_packs"],
        share_address=row["share_address"],
    )


def _label(path: Path, taken: set[str] = frozenset()) -> str:
    """A new library's name: its path's last component, or that with
    " (2)", " (3)"... when another library is already called it - two
    shares can both end in `Models`, and the page refuses two libraries
    of one name (relabel). `taken` is the casefolded names in use."""
    base = path.name or str(path)
    label, n = base, 2
    while label.casefold() in taken:
        label, n = f"{base} ({n})", n + 1
    return label


def _labels_in_use(conn: sqlite3.Connection) -> set[str]:
    return {row["label"].casefold() for row in library_db.library_folder_rows(conn)}


def sync(conn: sqlite3.Connection, config: Config) -> None:
    """The rows in step with the configuration.

    - A configured path with no row gets one, from the environment.
    - A row the Settings page added whose path the variable now names
      becomes the variable's, and comes back if it was set aside.
    - An environment row the variable no longer names is set aside.
    - A set-aside environment row it names again comes back.
    - A pack with no library is given the one its folder is in: a row
      written before its library was, or before schema 40.
    - An import with no library, made before schema 40, is given the
      first: there was one library then, and it was that one.

    Idempotent, and cheap when nothing changed: three reads and no write,
    so a command run beside a live server takes no lock for it.
    """
    configured = [str(path) for path in config.library_paths]
    rows = library_db.library_folder_rows(conn)
    known = {row["path"] for row in rows}
    environment = [row for row in rows if row["origin"] == library_db.ORIGIN_ENVIRONMENT]
    dropped = [row["id"] for row in environment if row["set_aside_at"] is None and row["path"] not in configured]
    returned = [row["id"] for row in environment if row["set_aside_at"] is not None and row["path"] in configured]
    claimed = [row for row in rows if row["origin"] == library_db.ORIGIN_PAGE and row["path"] in configured]
    for path in configured:
        if path not in known:
            label = _label(Path(path), _labels_in_use(conn))
            library_db.add_library_folder(conn, path, label, library_db.ORIGIN_ENVIRONMENT)
    if claimed:
        library_db.claim_library_folders_for_environment(conn, [row["id"] for row in claimed])
        returned += [row["id"] for row in claimed if row["set_aside_at"] is not None]
    if dropped:
        library_db.set_library_folders_aside(conn, dropped)
    if returned:
        library_db.bring_library_folders_back(conn, returned)
    if library_db.packs_waiting_for_a_library(conn):
        library_db.give_packs_their_library(conn)
    if config.stl_out_path is not None and library_db.imports_without_a_library(conn):
        library_db.give_imports_a_library(conn, folder_at(conn, config.stl_out_path).id)


def unrecorded(config: Config) -> list[LibraryFolder]:
    """The configured libraries as rows not yet written, for a pass that
    writes nothing - a dry run before the first sync. Their id is 0, which
    no row has, so no pack is in one."""
    return [
        LibraryFolder(
            id=0,
            path=path,
            label=_label(path),
            origin=library_db.ORIGIN_ENVIRONMENT,
            read_only=False,
            unavailable_since=None,
            set_aside_at=None,
            added_at="",
        )
        for path in config.library_paths
    ]


def folders(conn: sqlite3.Connection) -> list[LibraryFolder]:
    """Every library, set aside or not, oldest first."""
    return [_folder(row) for row in library_db.library_folder_rows(conn)]


def hold_thumbnails(conn: sqlite3.Connection, library: LibraryFolder, *, user_id: int | None) -> None:
    """Hold a library's thumbnails - *Pause thumbnails* on its tab: the
    backfill passes over its models, owed previews included, until
    release_thumbnails. For a library brought in to be cleaned up before a
    week of rendering, or one an admin wants left alone. Its thumbnail stage,
    the Import page's panel and the pre-check say so, and a new pack filed
    into it waits with the rest."""
    library_db.hold_library_folder_thumbnails(conn, library.id, user_id)
    logger.info("the thumbnails of the library %s are paused", library.label)


def release_thumbnails(conn: sqlite3.Connection, library: LibraryFolder) -> None:
    """Start a library's thumbnails: its tab's *Start thumbnails*. When
    they were held, the moment is recorded, and the backfill renders it
    after the libraries started before it (schema 60)."""
    library_db.release_library_folder_thumbnails(conn, library.id)
    logger.info("the thumbnails of the library %s are started", library.label)


def hold_every_library(conn: sqlite3.Connection, *, user_id: int | None) -> None:
    """Pause every library's thumbnails: the Import page's Pause."""
    library_db.hold_every_library_folder_thumbnails(conn, user_id)
    logger.info("the thumbnails of every library are paused")


def release_every_library(conn: sqlite3.Connection) -> None:
    """Start every library's thumbnails: the Import page's button."""
    library_db.release_every_library_folder_thumbnails(conn)
    logger.info("the thumbnails of every library are started")


def to_render(conn: sqlite3.Connection) -> list[LibraryFolder]:
    """The libraries whose thumbnails the backfill renders, in its order
    (library_db.library_folders_to_render)."""
    return [_folder(row) for row in library_db.library_folders_to_render(conn)]


def held_for_thumbnails(conn: sqlite3.Connection) -> list[LibraryFolder]:
    """The libraries, not set aside, whose thumbnails are held."""
    return [f for f in folders(conn) if f.thumbnails_held_at is not None and f.set_aside_at is None]


def folder(conn: sqlite3.Connection, folder_id: int) -> LibraryFolder | None:
    row = library_db.library_folder_row(conn, folder_id)
    return None if row is None else _folder(row)


def folder_at(conn: sqlite3.Connection, path: Path | str) -> LibraryFolder | None:
    """The library configured as exactly `path`."""
    row = library_db.library_folder_row_at(conn, str(path))
    return None if row is None else _folder(row)


def folder_of(conn: sqlite3.Connection, pack: Any) -> LibraryFolder | None:
    """The library a pack is in - a `packs` row, or anything with its
    `folder_id`. None for a pack outside every library."""
    folder_id = pack["folder_id"]
    return None if folder_id is None else folder(conn, folder_id)


def first_folder(conn: sqlite3.Connection, config: Config) -> LibraryFolder | None:
    """The library of OMNICHEST_STL_OUT_PATH's first path: the default's
    starting value. When the variable names none, as a container's image
    sets it, the oldest library added on the Libraries page that is
    neither set aside nor forgotten; None while there is no such
    library."""
    if config.stl_out_path is not None:
        return folder_at(conn, config.stl_out_path)
    return next((f for f in folders(conn) if f.set_aside_at is None and f.forgotten_at is None), None)


def default_folder(conn: sqlite3.Connection, config: Config) -> LibraryFolder | None:
    """Where a new pack goes when its category does not say: the library
    chosen on the Settings page (settings.DEFAULT_LIBRARY), or, until one
    is, the library of the first configured path - Config.stl_out_path, or
    with none configured the oldest library added (first_folder). A chosen
    library is returned even when it cannot be written now: intake then
    refuses with its sentence until another is chosen. None before the
    first sync, and while there is no library at all."""
    chosen = settings.saved_or_default(conn, settings.DEFAULT_LIBRARY)
    if chosen is not None:
        library = folder(conn, chosen)
        if library is not None:
            return library
    return first_folder(conn, config)


def takes_downloads(conn: sqlite3.Connection, config: Config, library: LibraryFolder | None) -> bool:
    """Whether a download goes to `library` when its category does not say:
    the default library, or, with none, the one being added (None: it is not
    in the list yet)."""
    default = default_folder(conn, config)
    return default is None or (library is not None and library.id == default.id)


class LibraryUnavailable(RuntimeError):
    """A library a pass needs is not there (state()). Raised by a pass
    that must not finish without it, with the library's label and why."""


@dataclass(frozen=True)
class FolderState:
    """What a library looks like right now (state())."""

    read_only: bool
    unavailable: bool
    #: Why it is unavailable, in a sentence; "" when it is not.
    why: str = ""
    #: Whether it is there and lists nothing.
    empty: bool = False


def is_read_only(path: Path) -> bool:
    """Whether the share `path` is on was mounted read-only."""
    return bool(os.statvfs(path).f_flag & os.ST_RDONLY)


def state(conn: sqlite3.Connection, library: LibraryFolder) -> FolderState:
    """Asked of the filesystem, never remembered: whether the library can
    be written, and whether it is there at all.

    **Unavailable** is a folder that is not a directory, or one that lists
    nothing while the database holds packs in it. The second is the case
    that matters: an unmounted share is usually an empty directory, and a
    library mapped wrong must never read as a library emptied - every pack
    in it reported missing, every model failing. Callers store what this
    found with remember(), so a page can say since when.
    """
    found = look(library.path, 0)
    if found.unavailable or not found.empty:
        return found
    return look(library.path, library_db.pack_count_in_library_folder(conn, library.id))


def look(path: Path, held: int) -> FolderState:
    """state(), of a library at `path` known to hold `held` packs: no
    database, so any thread may ask."""
    try:
        if not path.is_dir():
            return FolderState(read_only=False, unavailable=True, why=f"{path} is not a folder")
        with os.scandir(path) as entries:
            empty = next(entries, None) is None
        read_only = is_read_only(path)
    except OSError as e:
        return FolderState(read_only=False, unavailable=True, why=f"{path} cannot be read: {e.strerror or e}")
    if empty and held:
        packs = "pack" if held == 1 else "packs"
        return FolderState(
            read_only=read_only,
            unavailable=True,
            why=f"{path} is empty, but the library holds {held:,} {packs}. Is the share mounted?",
        )
    return FolderState(read_only=read_only, unavailable=False, empty=empty)


#: Called with each library found writable after being read-only, by
#: remember() - at startup, at the start of a pass, or before a writer.
#: The WebUI adds the start of the thumbnail backfill, which owes such a
#: library its previews.
_found_writable: list[Callable[[LibraryFolder], None]] = []


def when_found_writable(callback: Callable[[LibraryFolder], None]) -> Callable[[], None]:
    """Call `callback` with each library remember() finds writable after
    being read-only. Returns what takes it off again."""
    _found_writable.append(callback)
    return lambda: _found_writable.remove(callback)


def remember(conn: sqlite3.Connection, library: LibraryFolder, found: FolderState) -> None:
    """Store what state() found: `read_only`, and `unavailable_since` -
    the first time it was found missing, cleared once it is back. A
    library found writable after being read-only is told to whatever
    asked to hear it (when_found_writable)."""
    if library.id == 0:  # unrecorded(): no row to keep it in
        return
    if library_db.record_library_folder_state(
        conn, library.id, read_only=found.read_only, unavailable=found.unavailable
    ):
        logger.info("the library %s is writable again", library.label)
        for callback in list(_found_writable):
            try:
                callback(library)
            except Exception:  # noqa: BLE001 - a listener's failure is not the caller's
                logger.exception("could not act on %s becoming writable", library.label)


def look_at_every_library(conn: sqlite3.Connection) -> None:
    """state() asked of every library not set aside, and kept - at
    startup, so the pages and the dock start from what is true now."""
    for library in folders(conn):
        if library.set_aside_at is None:
            remember(conn, library, state(conn, library))


def library_of(conn: sqlite3.Connection, pack: Any) -> LibraryFolder:
    """The library a pack is in - a `packs` row - for a writer that is
    about to write into it. Raises RuntimeError, which every writer
    already catches from the containment guards, for a pack in none."""
    library = folder_of(conn, pack)
    if library is None:
        raise RuntimeError(f"“{pack['display_name']}” is at {pack['stl_out_path']}, which is in no library")
    return library


#: What a library the intake gate cannot file into cannot have: said by
#: the run's gate, the pre-check, the Settings page's default line and
#: the refusal to make it the default.
NO_NEW_PACKS = "no new pack can be filed into it"

#: How refusal() learns what a library is like: the share asked "now";
#: asked only "if refused" when last looked at; or "never" asked.
Ask = Literal["now", "if refused", "never"]


def _remembered(library: LibraryFolder) -> FolderState:
    """What state() last found, as remember() kept it: no reason."""
    return FolderState(read_only=library.read_only, unavailable=library.unavailable_since is not None)


def _refusal(library: LibraryFolder, found: FolderState, doing: str, consequence: str | None) -> str | None:
    so = consequence or f"nothing in it can be {doing}"
    if library.set_aside_at is not None:
        return f"“{library.label}” is set aside, so {so}."
    if found.unavailable:
        why = f" ({found.why})" if found.why else ""
        return f"“{library.label}” is not there{why}, so {so}."
    if found.read_only:
        return f"“{library.label}” is read-only (the share is mounted read-only), so {so}."
    return None


@dataclass(frozen=True)
class Refusal:
    """Whether a library may be written now (refusal()): false when it
    may; otherwise `sentence`, the one sentence that says why. `found` is
    what its share was found to be - asked now, or, when it was not asked
    (a library set aside, or one whose last state was trusted), what was
    last found, with no reason - for a caller that needs the state as
    well as the sentence. The sentence is worked out from the fields, so
    `dataclasses.replace(refused, doing=...)` says the same answer of
    something else without asking again."""

    library: LibraryFolder
    found: FolderState
    doing: str = ""
    consequence: str | None = None

    @property
    def sentence(self) -> str | None:
        """None when the library may be written; otherwise the sentence,
        ending "so nothing in it can be <doing>", or the consequence."""
        return _refusal(self.library, self.found, self.doing, self.consequence)

    def __bool__(self) -> bool:
        return self.sentence is not None


def refusal(
    conn: sqlite3.Connection,
    library: LibraryFolder,
    doing: str = "",
    *,
    ask: Ask = "now",
    keep: bool = True,
    consequence: str | None = None,
) -> Refusal:
    """Whether a writer may write into `library` now, and what its share was
    found to be: false when it may; otherwise its sentence, ending "so
    nothing in it can be <doing>": *"Models is read-only (the share is
    mounted read-only), so nothing in it can be renamed."* A `consequence`
    says something else in place of "nothing in it can be <doing>": the
    intake gate's NO_NEW_PACKS.

    `ask` is how it learns. **"now"**, for a writer about to write: the
    filesystem every time, never what was remembered, so a share
    remounted a minute ago is noticed by the next writer. **"if
    refused"**, for a page drawing its buttons (the pack page, the dock):
    a library last found writable is trusted, with no filesystem call,
    and its writer asks again when pressed; one last found read-only or
    missing is asked again now, or a share that came back would keep its
    buttons hidden with nothing left to press that would notice.
    **"never"**: what was last found. A library set aside is refused
    without asking: its share may be one somebody unmounted on purpose.

    What the share says is kept (remember()), so the pages learn it too -
    unless not to `keep`: a pre-check, which writes nothing."""
    if ask != "now" or library.set_aside_at is not None:
        trusted = Refusal(library, _remembered(library), doing, consequence)
        if ask == "never" or library.set_aside_at is not None or not trusted:
            return trusted
    found = state(conn, library)
    if keep:
        remember(conn, library, found)
    return Refusal(library, found, doing, consequence)


def read_refusal(conn: sqlite3.Connection, library: LibraryFolder) -> str | None:
    """None when a pack of `library` may be read again now
    (reconcile.read_pack_again); otherwise the sentence that refuses it.
    What a reading of every library passes over, a pack read alone
    passes over too (to_walk): a library set aside, one waiting for its
    review, and one that is not there. A read-only one is read like any
    other. Asked of the filesystem, and kept for the pages. The three
    sentences end alike, "so nothing in it is read"."""
    if library.set_aside_at is not None:
        return f"“{library.label}” is set aside, so nothing in it is read."
    if library.in_review:
        return f"“{library.label}” waits for its review on the Libraries page, so nothing in it is read until then."
    found = state(conn, library)
    remember(conn, library, found)
    if found.unavailable:
        return f"“{library.label}” is not there ({found.why}), so nothing in it is read."
    return None


def being_added(conn: sqlite3.Connection, library: LibraryFolder) -> bool:
    """Whether the tool is not done with adding `library`: it waits in the
    line, its first reading has not finished, or that reading waits for its
    review."""
    if library.in_review or library.id in library_db.library_folders_not_ready(conn):
        return True
    if any(one.folder_id == library.id for one in library_db.adding_line(conn)):
        return True
    begun = library_db.latest_import(conn, library.id) is not None
    return begun and not library_db.an_import_has_finished(conn, library.id)


class WriteRefused(RuntimeError):
    """A writer's library cannot be written now: refusal()'s sentence.
    A RuntimeError, as the containment guards raise, so a caller that
    already turns those into a message turns this into one too."""


def refuse_writes(conn: sqlite3.Connection, library: LibraryFolder, doing: str) -> None:
    """Raise WriteRefused with refusal()'s sentence, if there is one."""
    refused = refusal(conn, library, doing)
    if refused:
        raise WriteRefused(refused.sentence)


def one_library_of(conn: sqlite3.Connection, pack_ids: Any) -> int | None:
    """The library every pack in `pack_ids` is in, when there is exactly
    one - the scope a folder mover takes the library lock over. None when
    they span several, or one is in none: the whole collection. A pack
    that has gone counts for nothing: no writer touches it."""
    found = library_db.library_folders_of_packs(conn, list(pack_ids))
    return found[0] if len(found) == 1 else None


def shown_path(conn: sqlite3.Connection, pack: Any, libraries: list[LibraryFolder] | None = None) -> str:
    """A pack's folder as a confirmation shows it: inside its library,
    named by the library's label when there is more than one; and whole
    when it is in none.

    `libraries` is folders(conn), for a caller showing many packs to read
    once: Delete…'s confirmation asked for its pack's library and then for
    every library, two statements per pack, 402 of the 817 a 200-pack
    selection ran. Left out, it is read here."""
    if libraries is None:
        libraries = folders(conn)
    folder = Path(pack["stl_out_path"])
    library = next((f for f in libraries if f.id == pack["folder_id"]), None)
    if library is None or not folder.is_relative_to(library.path):
        return str(folder)
    relative = folder.relative_to(library.path).as_posix()
    several = sum(1 for f in libraries if f.set_aside_at is None) > 1
    return f"{library.label}: {relative}" if several else relative


def containing(libraries: list[LibraryFolder], path: Path | str) -> LibraryFolder | None:
    """The one of `libraries` that `path` is inside - strictly, compared
    as stored and never resolved, as folder_of_path_sql compares - the
    longest match winning. None for a path in none, and for a library's
    own root."""
    text = str(path)
    inside = [f for f in libraries if text.startswith(str(f.path).rstrip("/") + "/")]
    return max(inside, key=lambda f: len(str(f.path)), default=None)


def to_walk(
    conn: sqlite3.Connection, config: Config, folder_id: int | None = None, *, writes: bool = True
) -> tuple[list[tuple[LibraryFolder, FolderState]], list[str]]:
    """What a pass over the libraries walks: every one not set aside, or
    the one `folder_id` names, each asked first whether it is there.
    Returns those that are, each with what was found, and one line for
    each that is not - its label and why.

    A forgotten library is walked only when `folder_id` names it - by its
    own import. A pass over every library leaves it alone with a line: its
    rows were taken out on purpose, while its share is reworked by hand, and
    reconcile would bring every pack back. So is one whose first reading
    waits for review: until an admin says it is the right path, nothing but
    its import reads it, and nothing - a cleanup least of all - writes in
    it.

    A pass that `writes` syncs the rows first and keeps what it found,
    for the pages to say since when. One that does not - a dry run -
    writes nothing, and before the first sync walks the configured paths,
    which it may not record."""
    if writes:
        sync(conn, config)
    known = folders(conn)
    if not known and not writes:
        known = unrecorded(config)
    chosen = [f for f in known if f.set_aside_at is None and (folder_id is None or f.id == folder_id)]
    not_walked = []
    if folder_id is None:
        not_walked.extend(f"{f.label}: forgotten. Add it again to bring it back" for f in chosen if f.forgotten_at)
        not_walked.extend(
            f"{f.label}: waits for its review on the Libraries page"
            for f in chosen
            if f.in_review and not f.forgotten_at
        )
        chosen = [f for f in chosen if f.forgotten_at is None and not f.in_review]
    if folder_id is not None and not chosen:
        named = folder(conn, folder_id)
        not_walked.append(f"{named.label}: set aside" if named else f"library {folder_id}: there is none")
    walked = []
    for library in chosen:
        found = state(conn, library)
        if writes:
            remember(conn, library, found)
        if found.unavailable:
            logger.warning("did not walk the library %s: %s", library.label, found.why)
            not_walked.append(f"{library.label}: {found.why}")
        else:
            walked.append((library, found))
    return walked, not_walked


# --- the libraries on the pages ---


class LibraryRefused(ValueError):
    """A change to the libraries the page will not make, with the reason
    in the message - shown under the box it was typed into."""


#: The longest label the page takes: it is a name on a page, not a note.
MAX_LABEL = 60


def _resolved(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


def _overlap(path: Path, other: Path) -> str:
    """"inside" or "holds" when `path` is in `other` or `other` in it, or
    "" - compared as configured and as resolved, so neither a typed `..`
    nor a symlink can hide one inside the other."""
    for mine, theirs in ((path, other), (_resolved(path), _resolved(other))):
        if mine == theirs or mine.is_relative_to(theirs):
            return "inside"
        if theirs.is_relative_to(mine):
            return "holds"
    return ""


#: A folder in a container that no folder the template maps holds: what
#: is written there is gone at the next update of the container.
NOT_MAPPED = (
    "{path} is inside the container itself, not in a mapped folder, so what is written there is gone at the "
    "next update. Map the folder in the container's settings first, then add the path it has inside the "
    "container."
)


def checked_path(conn: sqlite3.Connection, config: Config, text: str, *, keep: tuple[int, ...] = ()) -> Path:
    """The container path the page was given, normalized, once it can be a
    library: there, a folder, listable, in no other library and holding
    none, and clear of stl_dl, stl_tmp and the config directory.
    LibraryRefused with the sentence otherwise. The libraries in `keep`
    are not counted as others - a library being re-pointed, and the empty
    one it takes the place of."""
    typed = str(text).strip()
    if not typed:
        raise LibraryRefused("Type the folder's path inside the container, such as /libraries/models.")
    if not typed.startswith("/"):
        raise LibraryRefused(f"{typed} is not a path inside the container: it starts with /.")
    path = Path(os.path.normpath(typed))
    if path == Path("/"):
        raise LibraryRefused("The whole container cannot be a library.")
    try:
        if not path.exists():
            raise LibraryRefused(
                f"There is no folder at {path} inside the container. Map the folder in the container's "
                "settings first, then add the path it has inside the container."
            )
        if not path.is_dir():
            raise LibraryRefused(f"{path} is a file, not a folder.")
        with os.scandir(path) as entries:
            next(entries, None)
    except OSError as e:
        raise LibraryRefused(f"{path} cannot be listed: {e.strerror or e}.") from None
    if share_address.inside_no_mapping(path):
        # 
        raise LibraryRefused(NOT_MAPPED.format(path=path))
    for library in folders(conn):
        if library.id in keep:
            continue
        overlap = _overlap(path, library.path)
        if overlap == "inside" and path == library.path:
            raise LibraryRefused(f"{path} is already the library “{library.label}”.")
        if overlap == "inside":
            raise LibraryRefused(f"{path} is inside the library “{library.label}” ({library.path}).")
        if overlap == "holds":
            raise LibraryRefused(f"{path} holds the library “{library.label}” ({library.path}).")
    for name, share in (
        ("stl_dl, where downloads arrive", config.stl_dl_path),
        ("stl_tmp, the scratch space", config.stl_tmp_path),
        ("the tool's own config folder", config.config_path),
        # A folder of their own since OMNICHEST_DATABASE_PATH /
        # OMNICHEST_BACKUP_PATH: the same folder as the config by default, and then
        # the line above has said it.
        ("the folder the database lives in", config.database_path),
        ("the folder the database's backups go into", config.backup_path),
        # None when not set.
        *((("the external folder the database's backups go into", config.external_backup_folder),)
          if config.external_backup_folder is not None else ()),
    ):
        overlap = _overlap(path, Path(share))
        if overlap:
            raise LibraryRefused(f"{path} {'is inside' if overlap == 'inside' else 'holds'} {name}.")
    return path


def never_read_at(conn: sqlite3.Connection, text: str) -> LibraryFolder | None:
    """The library already listed at the path typed that nothing has read:
    one the Docker template names, or one whose adding was left at its
    first step. *Add a library* adds it rather than refusing its path."""
    typed = os.path.normpath(str(text).strip()) if str(text).strip() else ""
    library = folder_at(conn, typed) if typed else None
    if library is None or library.set_aside_at is not None or library.in_review:
        return None
    if library_db.latest_import(conn, library.id) is not None:
        return None
    return None if library_db.pack_count_in_library_folder(conn, library.id) else library


def add(conn: sqlite3.Connection, config: Config, text: str, *, user_id: int | None) -> LibraryFolder:
    """A library an admin adds, on the first step of the Libraries page's
    wizard. The path of one set aside comes back as it was, with its
    packs; any other is checked (checked_path) and gets a row, and every
    pack already in it is given it. Its state is looked at straight away,
    so the page can say read-only."""
    sync(conn, config)
    typed = os.path.normpath(str(text).strip()) if str(text).strip().startswith("/") else str(text).strip()
    returning = folder_at(conn, typed)
    configured = {str(path) for path in config.library_paths}
    if returning is not None and returning.set_aside_at is not None:
        checked_path(conn, config, typed, keep=(returning.id,))
        origin = library_db.ORIGIN_ENVIRONMENT if typed in configured else library_db.ORIGIN_PAGE
        library_db.bring_library_folder_back_as(conn, returning.id, origin, user_id)
        library = folder(conn, returning.id)
    else:
        path = checked_path(conn, config, typed)
        folder_id = library_db.add_library_folder(
            conn, str(path), _label(path, _labels_in_use(conn)), library_db.ORIGIN_PAGE, user_id
        )
        library = folder(conn, folder_id)
    if library_db.packs_waiting_for_a_library(conn):
        library_db.give_packs_their_library(conn)
    remember(conn, library, state(conn, library))
    logger.info("the library %s (%s) was added on the Libraries page", library.label, library.path)
    return folder(conn, library.id)


def relabel(conn: sqlite3.Connection, library: LibraryFolder, text: str) -> str:
    """The name the WebUI calls a library by. Its path's last component
    until an admin renames it; one name per library."""
    label = " ".join(str(text).split())
    if not label:
        raise LibraryRefused("A library needs a name.")
    if len(label) > MAX_LABEL:
        raise LibraryRefused(f"A library's name is at most {MAX_LABEL} characters.")
    for other in folders(conn):
        if other.id != library.id and other.label.casefold() == label.casefold():
            raise LibraryRefused(f"Another library is called “{other.label}”.")
    library_db.set_library_folder_label(conn, library.id, label)
    return label


def set_share(conn: sqlite3.Connection, library: LibraryFolder, text: str) -> str | None:
    """The share a library is on, as computers open it: `smb://server/share`
    from any of its spellings, or None for an empty box. Every helper hears
    it within one wait."""
    try:
        address = share_address.parse(text)
    except share_address.AddressRefused as exc:
        raise LibraryRefused(str(exc)) from None
    if address != library.share_address:
        library_db.set_library_folder_share(conn, library.id, address)
        logger.info(
            "the share of the library %s is now %s, was %s",
            library.label,
            address or "none",
            library.share_address or "none",
        )
    return address


#: What remove() did.
SET_ASIDE, REMOVED = "set aside", "removed"


def remove(conn: sqlite3.Connection, config: Config, library: LibraryFolder) -> str:
    """Take a library the page added off the list: set aside while it
    holds packs, which keep their rows, and gone when it holds none. One
    from the variable is set aside only by taking its path out of the
    variable, and once it is, it goes as any other does. The default
    library is not removed until another is chosen."""
    if library.origin == library_db.ORIGIN_ENVIRONMENT and library.set_aside_at is None:
        raise LibraryRefused(
            f"“{library.label}” is named in OMNICHEST_STL_OUT_PATH: take its path out of the variable to set it aside."
        )
    default = default_folder(conn, config)
    if default is not None and default.id == library.id:
        raise LibraryRefused(f"“{library.label}” is the default library: choose another one first.")
    if library_db.pack_count_in_library_folder(conn, library.id):
        if library.set_aside_at is not None:
            raise LibraryRefused(f"“{library.label}” holds packs: forget it first.")
        library_db.set_library_folders_aside(conn, [library.id])
        logger.info("the library %s was set aside on the Libraries page", library.label)
        return SET_ASIDE
    library_db.delete_library_folder(conn, library.id)
    logger.info("the library %s, which held no packs, was removed on the Libraries page", library.label)
    return REMOVED


def holds_one_of(folder: Path, wanted: Iterable[str]) -> bool:
    """Whether any of the paths `wanted`, each below `folder`, is there.
    Only one whose first folder is in `folder`'s own listing is asked for:
    a wrong folder is told by that listing, however many are wanted."""
    try:
        with os.scandir(folder) as entries:
            names = {entry.name for entry in entries}
    except OSError:
        return False
    return any(path.partition("/")[0] in names and os.path.lexists(folder / path) for path in wanted)


def below(root: Path | str, paths: Iterable[str]) -> list[str]:
    """`paths` as they are below `root`, those that are."""
    prefix = str(root).rstrip("/") + "/"
    return [path[len(prefix):] for path in paths if path.startswith(prefix)]


def new_place(
    conn: sqlite3.Connection, config: Config, library: LibraryFolder, text: str
) -> tuple[Path, int | None]:
    """The path typed for a library, once the library can be there, and
    the empty library already listed there that it takes the place of, if
    any. LibraryRefused with the sentence otherwise."""
    typed = os.path.normpath(str(text).strip()) if str(text).strip().startswith("/") else str(text).strip()
    there = folder_at(conn, typed)
    absorbing = None
    if there is not None and there.id != library.id:
        if library_db.pack_count_in_library_folder(conn, there.id):
            raise LibraryRefused(f"{typed} is already the library “{there.label}”, which holds packs.")
        absorbing = there.id
    path = checked_path(conn, config, typed, keep=tuple(i for i in (library.id, absorbing) if i is not None))
    return path, absorbing


def repoint(conn: sqlite3.Connection, config: Config, library: LibraryFolder, text: str) -> tuple[int, int]:
    """A set-aside library's share at a new container path: its path, and
    every pack's and print job's under it, rewritten in one transaction
    (library_db.repoint_library_folder). Ids do not change.

    The new path must be one checked_path takes. One that is already a
    library is refused if that library holds packs; an empty one - what
    `sync` adds when the variable is changed to the share's new path - is
    taken over, so the variable's new path and the old library's packs
    end up one library. The library is the variable's when the variable
    names the new path, and the page's otherwise. Its own path, given
    again, simply brings it back.

    A folder with none of the library's packs is refused: the next
    refresh would find every pack of it missing, and take what is there
    for new packs."""
    if library.set_aside_at is None:
        raise LibraryRefused(f"“{library.label}” is in use: only a library set aside can be given a new path.")
    sync(conn, config)
    path, absorbing = new_place(conn, config, library, text)
    packs = below(library.path, library_db.pack_paths_in_library_folder(conn, library.id))
    if packs and not holds_one_of(path, packs):
        raise LibraryRefused(f"No pack of {library.label} is in {path}. The path was not changed.")
    configured = {str(p) for p in config.library_paths}
    origin = library_db.ORIGIN_ENVIRONMENT if str(path) in configured else library_db.ORIGIN_PAGE
    rewritten = library_db.repoint_library_folder(conn, library.id, str(path), origin=origin, absorbing=absorbing)
    moved = folder(conn, library.id)
    remember(conn, moved, state(conn, moved))
    logger.info(
        "the library %s now points at %s (was %s): %d pack(s) and %d print job(s) rewritten",
        library.label, path, library.path, *rewritten,
    )
    return rewritten


def choose_default(conn: sqlite3.Connection, config: Config, folder_id: int, *, user_id: int | None) -> LibraryFolder:
    """Make the library `folder_id` the default, refusing one that is set
    aside, not there or read-only, with its sentence."""
    library = folder(conn, folder_id)
    if library is None:
        raise LibraryRefused("There is no such library.")
    refused = refusal(conn, library, consequence=NO_NEW_PACKS)
    if refused:
        raise LibraryRefused(refused.sentence)
    settings.save(conn, settings.DEFAULT_LIBRARY, str(library.id), user_id=user_id)
    return library


# --- a library that is not there, for viewers and downloads ---


def is_away(library: LibraryFolder | None) -> bool:
    """Set aside, or not there when last looked at: its packs are hidden
    from viewers (library_db.visible_to_viewers_sql) and badged for an
    admin."""
    return library is not None and (library.set_aside_at is not None or library.unavailable_since is not None)


def away_refusal(conn: sqlite3.Connection, library: LibraryFolder | None, consequence: str) -> str | None:
    """The sentence a download gives when its pack's library is set aside
    or not there - asked of the share now, never remembered - or None.
    A read-only library is no reason: reading is all a download does."""
    if library is None:
        return None
    if library.set_aside_at is not None:
        return f"“{library.label}” is set aside, so {consequence}."
    found = state(conn, library)
    remember(conn, library, found)
    if found.unavailable:
        return f"“{library.label}” is not there ({found.why}), so {consequence}."
    return None


#: When each library remembered missing was last asked again, by
#: look_again_at_missing: a monotonic clock reading per path, per process.
_last_asked: dict[str, float] = {}
#: How often a page may ask again about a library remembered missing.
ASK_AGAIN_SECONDS = 30.0


def look_again_at_missing(conn: sqlite3.Connection) -> None:
    """Ask again about each library remembered as not there - at most
    once every ASK_AGAIN_SECONDS each - so that its packs come back to
    viewers soon after the share does, without a pass having to run
    first. A library remembered there costs nothing: it is not asked."""
    now = time.monotonic()
    for library in folders(conn):
        if library.set_aside_at is not None or library.unavailable_since is None:
            continue
        key = str(library.path)
        if key in _last_asked and now - _last_asked[key] < ASK_AGAIN_SECONDS:
            continue
        _last_asked[key] = now
        remember(conn, library, state(conn, library))
