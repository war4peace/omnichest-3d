"""Names inside a library's packs that a Windows computer cannot open, and renaming them to
names it can.

An archive brings its own folder and file names, and some cannot exist on Windows: a name ending
in a space or a dot, one holding a character Windows keeps (`<>:"|?*`, the backslash, a control
character), or a device name such as `CON`. The pages refuse such a name when a user types it,
and the naming chain repairs one in a download's name, but a name inside a pack passes neither -
nor a pack's own folder in a library imported with one, which the list names too. Over the
share, Samba shows it under a mangled 8.3 name: Explorer opened `Orelaia The ?entaur Bard` as
`OGSICJ~0`. The helper opens a model by its real name, refuses every one of these before it
tries (winpath.CheckSegment), and so could not open 582 models of one library.

They are renamed on the share: a trailing space or dot is taken off, `?` becomes `_` and `:`
becomes `-`, and any other character Windows cannot hold becomes `_`. The list comes first -
worked out by a look, a job in the import's slot, and kept as the library's record,
`windows_names/<library id>.json`, since reading every path of a large library takes seconds on
every open - and the rename does only what the list showed, one name at a time, each folder or
file renamed on the share and then every row that names a path at or below it rewritten in one
transaction - so a model keeps its id, and with it its thumbnail, marks, printed state and
orientation, and what the content index read is not read again. A rename the share will not make
keeps that name, with the reason, and the list goes on.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
from collections import defaultdict
from collections.abc import Collection
from dataclasses import asdict, dataclass, replace
from pathlib import Path, PurePosixPath

from omnichest3d import access_problems, change_list, deletions, library_db, library_folders, previews_folder
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.execution import look_records
from omnichest3d.naming.windows import REPLACEMENTS, windows_name  # noqa: F401 - the one definition

logger = logging.getLogger(__name__)

_DEVICE = re.compile(r"(?:^|/)(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:[./]|$)", re.IGNORECASE)
_DEVICE_WORDS = ("con", "prn", "aux", "nul", "com", "lpt")


def _maybe_unopenable(path: str) -> bool:
    """A first look at a whole path, so that a million of them are not
    split into names one by one: true for every path windows_name would
    change a name in, and for a few it would not (a non-breaking space is
    not printable, and is allowed). windows_name decides.

    Plain string tests, each a loop in C: one regex over one library's
    1.8 million paths took 3.8 s, these take 2.3."""
    return (
        "?" in path or ":" in path or "<" in path or ">" in path or '"' in path or "|" in path or "*" in path
        or "\\" in path
        or not path.isprintable()
        or " /" in path or "./" in path or path[-1:] in (" ", ".")
        or (any(word in path.lower() for word in _DEVICE_WORDS) and _DEVICE.search(path) is not None)
    )


@dataclass(frozen=True)
class Rename:
    """One folder or file to rename, inside one pack."""

    pack_id: int
    pack: str
    #: Its path inside the pack, as it is now.
    old: str
    #: What it will be called. Its folder keeps its own old name until it
    #: is renamed too, which happens after this one: deepest first.
    new_name: str
    #: Its path once every rename above it is made, as the list shows it.
    after: str
    is_folder: bool
    #: Model files, and indexed files, at or below it.
    models: int
    files: int
    #: Why it is not renamed, or "" when it is.
    kept: str = ""
    #: The pack's own folder, by its name now, when this renames that -
    #: `old` is then "" - or "".
    folder: str = ""

    @property
    def depth(self) -> int:
        return self.old.count("/")

    @property
    def is_pack(self) -> bool:
        """The pack's own folder: renamed as the pack page renames a pack,
        after every name inside it."""
        return not self.old


@dataclass(frozen=True)
class Listing:
    library_id: int
    renames: tuple[Rename, ...]
    #: When the look that found them ran, for a list a record holds.
    looked_at: str = ""

    @property
    def to_rename(self) -> list[Rename]:
        return [r for r in self.renames if not r.kept]

    @property
    def kept(self) -> list[Rename]:
        return [r for r in self.renames if r.kept]

    @property
    def models(self) -> int:
        """Model files that are under a name being renamed, each once."""
        return sum(r.models for r in self.to_rename if not _under_another(r, self.to_rename))

    @property
    def by_pack(self) -> list[tuple[str, list[Rename]]]:
        packs: dict[str, list[Rename]] = defaultdict(list)
        for r in self.renames:
            packs[r.pack].append(r)
        return sorted(packs.items(), key=lambda item: item[0].lower())


def _under_another(rename: Rename, others: list[Rename]) -> bool:
    return any(
        o.pack_id == rename.pack_id and o is not rename and (o.is_pack or rename.old.startswith(o.old + "/"))
        for o in others
    )


def _final(path: str) -> str:
    return "/".join(windows_name(part) for part in path.split("/"))


def windows_renames(
    conn: sqlite3.Connection, library: library_folders.LibraryFolder, pack_ids: Collection[int] | None = None
) -> Listing:
    """Every folder and file in `library`'s packs - or in `pack_ids`
    among them - whose name a Windows computer cannot open, from what the
    database knows: the model files, and every file the content index
    has read. A pack marked gone is left out: its folder is not there to
    rename.

    The whole library is one read of each table, about three seconds at
    one library's 753,316 models and 1,035,034 indexed files: the rows
    are filtered here rather than joined to their packs, which was five
    times slower. A few packs are read by their own index.

    A pack's own folder is one too: the naming chain gives a download's
    folder a name Windows can hold, but a library imported, or a folder
    made by hand, can hold one that is not.
    """
    pack_rows = [
        row
        for row in conn.execute(
            "SELECT id, display_name, stl_out_path FROM packs WHERE folder_id = ? AND missing_since IS NULL",
            (library.id,),
        )
        if pack_ids is None or row["id"] in pack_ids
    ]
    packs = {row["id"]: row["display_name"] for row in pack_rows}
    paths: dict[int, dict[str, bool]] = defaultdict(dict)  # pack -> path -> is a model
    for table, is_model in (("pack_files", False), ("models", True)):
        if pack_ids is None:
            rows = conn.execute(f"SELECT pack_id, relative_path FROM {table}")
        else:
            rows = (
                (pack_id, relative_path)
                for pack_id in packs
                for (relative_path,) in conn.execute(
                    f"SELECT relative_path FROM {table} WHERE pack_id = ?", (pack_id,)
                )
            )
        for pack_id, relative_path in rows:
            if pack_id in packs and _maybe_unopenable(relative_path):
                paths[pack_id][relative_path] = paths[pack_id].get(relative_path, False) or is_model
    renames: list[Rename] = []
    for pack_id, found in paths.items():
        elements: dict[str, list[int]] = {}  # old element path -> [models, files]
        for relative_path, is_model in found.items():
            parts = relative_path.split("/")
            for depth, part in enumerate(parts):
                if windows_name(part) != part:
                    counts = elements.setdefault("/".join(parts[: depth + 1]), [0, 0])
                    counts[0] += is_model
                    counts[1] += 1
        if not elements:
            continue
        clashes = _clashes(conn, pack_id, elements)
        for old, (models, files) in elements.items():
            name = PurePosixPath(old).name
            renames.append(
                Rename(
                    pack_id=pack_id,
                    pack=packs[pack_id],
                    old=old,
                    new_name=windows_name(name),
                    after=_final(old),
                    is_folder=old not in found,
                    models=models,
                    files=files,
                    kept=clashes.get(old, ""),
                )
            )
    renames.extend(_pack_folders(conn, pack_rows))
    renames.sort(key=lambda r: (r.pack.lower(), r.pack_id, r.old))
    return Listing(library.id, tuple(renames))


# --- the look, and its record ----------------------------------

#: The import slot's job that looks for them.
WINDOWS_LOOK_ACTION = "windows_names_looking"


class NamesRefused(RuntimeError):
    """A look cannot start: the sentence says why."""


@dataclass(frozen=True)
class Record:
    """What the last look found in a library: the names to rename, as the
    page lists them."""

    folder_id: int
    library_path: str
    looked_at: str
    renames: tuple[Rename, ...]


def save(config_path: Path, record: Record) -> None:
    look_records.save(
        config_path,
        look_records.WINDOWS_NAMES,
        folder_id=record.folder_id,
        library_path=record.library_path,
        looked_at=record.looked_at,
        body={"renames": [asdict(r) for r in record.renames]},
    )


def load(config_path: Path, library: library_folders.LibraryFolder) -> Record | None:
    """The last look's record, or None - none taken, or taken of a path
    the library no longer has (look_records.load)."""

    def decode(looked_at: str, doc: dict) -> Record:
        return Record(
            folder_id=library.id,
            library_path=str(library.path),
            looked_at=looked_at,
            renames=tuple(Rename(**r) for r in doc["renames"]),
        )

    return look_records.load(config_path, look_records.WINDOWS_NAMES, library, decode)


def forget(config_path: Path, folder_id: int) -> None:
    look_records.forget(config_path, look_records.WINDOWS_NAMES, folder_id)


def listing_of(record: Record) -> Listing:
    """The list a record holds: what the page shows."""
    return Listing(record.folder_id, record.renames, record.looked_at)


def _sorted(renames: Collection[Rename]) -> tuple[Rename, ...]:
    return tuple(sorted(renames, key=lambda r: (r.pack.lower(), r.pack_id, r.old)))


@dataclass
class NamesLooked:
    """What a look found, once it is done."""

    listing: Listing | None = None
    finished: bool = False

    def summary(self) -> str:
        if not self.finished or self.listing is None:
            return "Stopped; nothing was kept. Press Refresh to finish."
        found = self.listing
        names, packs = len(found.to_rename), len(found.by_pack)
        line = (
            f"Found {names:,} name{'' if names == 1 else 's'} a Windows computer cannot open in "
            f"{packs:,} pack{'' if packs == 1 else 's'}."
            if names
            else "Found no name a Windows computer cannot open."
        )
        kept = len(found.kept)
        if kept:
            left = "keeps its name" if kept == 1 else "keep their names"
            line += f" {kept:,} {left}: the page says why."
        return line


def look_for_windows_names(
    config: Config, folder_id: int, *, cancel: threading.Event | None = None
) -> NamesLooked:
    """Work out the list from the database, and keep it as the library's
    record. A stopped look keeps nothing: the record before it stays."""
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        library = library_folders.folder(conn, folder_id)
        if library is None:
            raise NamesRefused("There is no such library.")
        found = windows_renames(conn, library)
        result = NamesLooked()
        if is_cancelled(cancel):
            return result
        record = Record(library.id, str(library.path), look_records.stamp(), found.renames)
        save(config.config_path, record)
        result.listing = listing_of(record)
        result.finished = True
        return result
    finally:
        conn.close()


def look_again_at(
    config_path: Path, conn: sqlite3.Connection, library: library_folders.LibraryFolder, pack_ids: Collection[int]
) -> None:
    """The record's names in `pack_ids` worked out again from the
    database, after they were renamed: the page lists what is left. A
    few packs are read by their own index."""
    record = load(config_path, library)
    if record is None or not pack_ids:
        return
    fresh = windows_renames(conn, library, pack_ids=set(pack_ids))
    kept = [r for r in record.renames if r.pack_id not in pack_ids]
    save(config_path, replace(record, renames=_sorted([*kept, *fresh.renames])))


def _pack_folders(conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> list[Rename]:
    """The packs whose own folder's name a Windows computer cannot open,
    each to be renamed as its page renames it - kept when a folder of the
    new name is a pack of its category already (the share is asked again
    when the rename is made)."""
    taken = {row["stl_out_path"] for row in rows}
    found = []
    for row in rows:
        path = PurePosixPath(row["stl_out_path"])
        new = windows_name(path.name)
        if new == path.name:
            continue
        models = conn.execute("SELECT COUNT(*) FROM models WHERE pack_id = ?", (row["id"],)).fetchone()[0]
        files = conn.execute("SELECT COUNT(*) FROM pack_files WHERE pack_id = ?", (row["id"],)).fetchone()[0]
        clash = str(path.with_name(new)) in taken
        found.append(
            Rename(
                pack_id=row["id"],
                pack=row["display_name"],
                old="",
                new_name=new,
                after="",
                is_folder=True,
                models=models,
                files=files,
                kept=f"a pack called “{new}” is already in {path.parent.name}" if clash else "",
                folder=path.name,
            )
        )
    return found


def _clashes(conn: sqlite3.Connection, pack_id: int, elements: dict[str, list[int]]) -> dict[str, str]:
    """The renames in one pack whose new name is taken in its own folder -
    by a folder or file already called that, or by another rename - and
    why. Read from every path the pack's rows name; the share is asked
    again when the rename is made.

    Its own folder, under the folder's present name, is the only place to
    look. Deepest first, a rename is made before its folder's; and if the
    folder's own new name was free, nothing below it can be taken."""
    every: set[str] = set()
    for table in ("pack_files", "models"):
        for (relative_path,) in conn.execute(f"SELECT relative_path FROM {table} WHERE pack_id = ?", (pack_id,)):
            parts = relative_path.split("/")
            every.update("/".join(parts[: depth + 1]) for depth in range(len(parts)))
    targets: dict[str, list[str]] = defaultdict(list)
    for old in elements:
        path = PurePosixPath(old)
        targets[path.with_name(windows_name(path.name)).as_posix()].append(old)
    clashes = {}
    for target, olds in targets.items():
        for old in olds:
            if target in every or len(olds) > 1:
                other = next((o for o in olds if o != old), target)
                clashes[old] = f"“{PurePosixPath(other).name}” would have the same name there"
    return clashes


@dataclass(frozen=True)
class LeftBehind:
    """What the share still showed under a name after renaming it: a
    second copy it held on another disk."""

    rename: Rename
    #: The copies the same as their counterpart under the new name,
    #: removed - "." for the renamed file itself.
    removed: tuple[str, ...]
    #: What is still there under the old name, not the same: kept.
    kept: tuple[str, ...]


@dataclass(frozen=True)
class RenameResult:
    renamed: tuple[Rename, ...]
    kept: tuple[Rename, ...]
    left_behind: tuple[LeftBehind, ...] = ()

    def summary(self) -> str:
        folders = sum(r.is_folder for r in self.renamed)
        files = len(self.renamed) - folders
        done = " and ".join(
            part
            for part in (
                f"{folders:,} folder{'' if folders == 1 else 's'}" if folders else "",
                f"{files:,} file{'' if files == 1 else 's'}" if files else "",
            )
            if part
        )
        line = f"Renamed {done}." if done else "Nothing was renamed."
        if self.kept:
            line += f" {len(self.kept):,} kept as {'it was' if len(self.kept) == 1 else 'they were'}: see why below."
        if self.left_behind:
            line += (
                f" The share showed a second copy under {len(self.left_behind):,} of the old names"
                " afterward: see below."
            )
        return line


def rename_for_windows(
    conn: sqlite3.Connection,
    config: Config,
    library: library_folders.LibraryFolder,
    shown: Collection[tuple[int, str]],
    who: str,
) -> RenameResult:
    """Rename what the list showed - `shown`, as (pack id, old path) - and
    nothing else, deepest first, so a folder is renamed after everything
    in it and each rename's own path is still the one the rows hold.

    Each is renamed on the share and then in the rows (rename_in_pack); a
    rename the rows refuse is undone on the share. One that is no longer
    there, whose new name the share already holds, or that the share would
    not rename, is kept and says why, and the rest go on. A pack's own
    folder goes last of its pack, renamed as the pack page renames a pack
    (execution/renaming.py) - its row, its folder and the share's second
    copy with it. The caller holds the library's lock and has checked the
    library can be written."""
    listing = windows_renames(conn, library, pack_ids={pack_id for pack_id, _old in shown})
    folders = {
        row["id"]: Path(row["stl_out_path"])
        for row in conn.execute("SELECT id, stl_out_path FROM packs WHERE folder_id = ?", (library.id,))
    }
    renamed: list[Rename] = []
    kept: list[Rename] = []
    left_behind: list[LeftBehind] = []
    for rename in sorted(listing.renames, key=lambda r: (r.pack_id, r.is_pack, -r.depth, r.old)):
        if (rename.pack_id, rename.old) not in shown:
            continue
        if rename.kept:
            kept.append(rename)
            continue
        if rename.is_pack:
            why = _rename_pack(conn, config, rename, who)
            (kept.append(replace(rename, kept=why)) if why else renamed.append(rename))
            continue
        source = folders[rename.pack_id] / rename.old
        target = source.with_name(rename.new_name)
        why = _cannot_rename(source, target, rename.is_folder)
        if why:
            kept.append(replace(rename, kept=why))
            continue
        new_path = PurePosixPath(rename.old).with_name(rename.new_name).as_posix()
        kind = change_list.FOLDER if rename.is_folder else change_list.FILE
        with change_list.making(change_list.RENAMED, kind, source, became=target, why=NOT_ALLOWED) as change:
            why = _share_renames(source, target, "folder" if rename.is_folder else "file")
            if why:
                kept.append(replace(rename, kept=why))
                continue
            try:
                library_db.rename_in_pack(conn, rename.pack_id, rename.old, new_path)
            except Exception:
                os.rename(target, source)
                raise
            change.done()
        logger.info("renamed for Windows by %s: %s -> %s", who, source, target.name)
        renamed.append(rename)
        # An Unraid share can hold the name on another disk too, and show
        # that copy once this one is renamed: a `Body 1:6.stl` can come back
        # beside `Body 1-6.stl`. What is the same as its counterpart goes;
        # anything else stays, and is said.
        if os.path.lexists(source):
            left = deletions.remove_left_behind(source, target)
            left_behind.append(LeftBehind(rename, tuple(left.copies), tuple(left.different)))
        if not rename.is_folder and rename.models:
            kept.extend(_rename_previews(conn, rename, folders[rename.pack_id], new_path, who))
    return RenameResult(tuple(renamed), tuple(kept), tuple(left_behind))


#: Why a name is on the list of what adding a library changed.
NOT_ALLOWED = "Windows does not allow this name."


def _rename_pack(conn: sqlite3.Connection, config: Config, rename: Rename, who: str) -> str:
    """A pack's own folder renamed for Windows, as its page renames it: ""
    once it is, otherwise why not, with nothing moved."""
    from omnichest3d.execution import renaming

    try:
        plan = renaming.plan_rename(conn, config, pack_id=rename.pack_id, new_name=rename.new_name)
        if plan.source.name != rename.folder:
            return f"its folder was renamed meanwhile, to “{plan.source.name}”"
        change = change_list.pack_rename(plan.source, plan.destination, NOT_ALLOWED)
        renaming.apply_rename(conn, config, plan, change=change)
    except (renaming.RenameRefused, RuntimeError, OSError) as exc:
        return str(exc)
    logger.info("renamed for Windows by %s: the pack folder %s -> %s", who, rename.folder, rename.new_name)
    return ""


def _cannot_rename(source: Path, target: Path, is_folder: bool) -> str:
    what = "folder" if is_folder else "file"
    if not os.path.lexists(source):
        return f"the {what} is no longer there"
    if os.path.lexists(target):
        return f"a {what} called “{target.name}” is already there"
    return ""


def _share_renames(source: Path, target: Path, what: str) -> str:
    """Rename on the share: "" once it is, otherwise why not - a share
    that stops answering or refuses mid-list. `what` names it in the
    reason: "file", "folder", "preview"."""
    try:
        os.rename(source, target)
    except OSError as exc:
        if access_problems.is_absent(exc):
            return f"the {what} is no longer there"
        return f"the {what} could not be renamed: {access_problems.report(source, exc, doing='rename')}"
    return ""


def _rename_previews(conn: sqlite3.Connection, model: Rename, pack_dir: Path, new: str, who: str) -> list[Rename]:
    """A renamed model's previews, `_img_/<stem><suffix>` beside it for every
    suffix the readers try (previews_folder.previews_of: `.jpg`, and the `.png`
    of the earlier format), take the model's new stem, so that each is still
    found as that model's. One the list renamed already, under the same rule,
    is not there to move. A rename the rows refuse is undone on the share, as
    the model's is; one the share would not make is returned as kept, with the
    reason.

    A preview named by the model's whole name follows it under its new whole
    name. One named by its stem that would land on another model's stem there
    is named by the whole name from now on, so the two do not share a picture."""
    kept: list[Rename] = []
    row = conn.execute(
        "SELECT id, preview_by_name FROM models WHERE pack_id = ? AND relative_path = ?", (model.pack_id, new)
    ).fetchone()
    by_name = bool(row is not None and row["preview_by_name"])
    to_name = by_name
    if row is not None and not by_name:
        beside = [other["relative_path"] for other in library_db.models_beside(conn, model.pack_id, new)]
        if previews_folder.shares_a_stem(new, beside):
            to_name = True
            with conn:
                conn.execute("UPDATE models SET preview_by_name = 1 WHERE id = ?", (row["id"],))
    # A stem's `.png`, written by an old version, has no whole name's to
    # go to, and stays: zip stops at the shorter.
    olds, news = previews_folder.previews_of(model.old, by_name), previews_folder.previews_of(new, to_name)
    for preview, moved in zip(olds, news, strict=False):
        one = _rename_preview(conn, model, pack_dir, preview, moved, who)
        if one is not None:
            kept.append(one)
    return kept


def _rename_preview(
    conn: sqlite3.Connection, model: Rename, pack_dir: Path, preview: str, moved: str, who: str
) -> Rename | None:
    name = PurePosixPath(moved).name
    if preview == moved or not os.path.lexists(pack_dir / preview) or os.path.lexists(pack_dir / moved):
        return None
    was, now = pack_dir / preview, pack_dir / moved
    with change_list.making(
        change_list.RENAMED, change_list.FILE, was, became=now, why="The picture follows its model."
    ) as change:
        why = _share_renames(was, now, "preview")
        if not why:
            change.done()
    if why:
        return Rename(
            pack_id=model.pack_id,
            pack=model.pack,
            old=preview,
            new_name=name,
            after=moved,
            is_folder=False,
            models=0,
            files=1,
            kept=f"its model was renamed, but {why}",
        )
    try:
        library_db.rename_in_pack(conn, model.pack_id, preview, moved)
    except Exception:
        os.rename(pack_dir / moved, pack_dir / preview)
        raise
    logger.info("renamed for Windows by %s: %s -> %s", who, pack_dir / preview, name)
    if os.path.lexists(pack_dir / preview):
        deletions.remove_left_behind(pack_dir / preview, pack_dir / moved)
    return None
