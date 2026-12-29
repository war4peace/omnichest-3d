"""A tree that arrives in a library, put in the shape a pack has
(architecture.md, "Extraction, nested archives and compaction").

Two arrivals today, each getting its tree its own way into a folder
under `stl_tmp`: a download, extracted or copied by the run, which
becomes a pack or is added to the pack it matches
(runner._prepare_the_tree), and an archive Process archives opens into
its pack (archives_action). From there the tree goes through the same
steps, in one order, and the order is the whole value of it:

3. **Made writable**, first: a file cannot be unlinked out of a `0o555`
   folder, and every step below unlinks.
4. **Every link dropped**, before anything below can follow one: a copy
   across shares turned a link into the bytes it led to, and the
   thumbnailer wrote through one. Then **every name that is not UTF-8
   read** in the DOS code page it was written in (dos_names): the
   library's share refuses such a name, and the move would fail the
   whole arrival. Again after step 7, for what an archive inside
   brought.
5. **A Mac's files stripped**, before the archives inside are opened:
   `._Inner.zip` is a 300-byte fork with an archive suffix, and an
   archive inside that does not open fails the whole arrival.
6. **The library's junk swept**, before the archives inside are opened
   for the same reason: `_Arm.zip` is a Mac's Finder data whose `._`
   became `_`.
7. **The archives inside opened**, each inner tree made writable, its
   links dropped, its Mac's files stripped and its one folder moved up
   as it opens, a set of volumes as one archive (nested_archives).
8. **The junk swept again**, when an archive inside was opened, for
   what it brought - before the folders move up, since a `Thumbs.db`
   beside a pack's one folder keeps that folder from moving up.
9. **A folder holding nothing but one folder moved up** (compaction),
   once nothing above it will remove a file.

`name_files`, the run's alone:

10. **Files without an extension named** by their content, after the
    archives inside are opened: a zip named here stays a zip in the
    pack, as the Files without an extension page leaves one, rather
    than an archive that does not open failing the whole arrival.
11. **Mislabelled files renamed**, after compaction: the list is made
    before any rename, and compaction moves whole folders.

Process archives leaves both to the Extensions and dates step, which
comes right after it (architecture.md, "Archives inside the packs").

`pictures_carried_in`, last:

12. **The author's `_img_` pictures read**, after every move, and before
    the arrival writes anything of the tool's own into the pack: a video
    cover's `_img_/<stem>.poster.jpg` is the tool's.

Steps 1 and 2, the folder made and the tree put in it, are each
arrival's own, and so is 13, the run's alone: **the dates in the future
set back** (future_dates.set_back_in_tree), after the pictures
downloaded beside the archive are copied in, which are not here, and
Process archives leaves them to that step too.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from omnichest3d.constants import IMG_FOLDER_NAME
from omnichest3d.execution import dos_names, junk, lost_extensions, mislabeled
from omnichest3d.execution.compaction import CompactionStep, compact_destination
from omnichest3d.execution.dispatch import ExecutionOp, UnitExecutionResult, drop_symlinks, make_tree_writable
from omnichest3d.execution.nested_archives import extract_nested_archives
from omnichest3d.macos_metadata import strip_macos_metadata

logger = logging.getLogger(__name__)

#: Handed each step as the run's journal records it.
OnStep = Callable[[ExecutionOp], None]


@dataclass(frozen=True)
class Shaped:
    """What `shape` did: step 7's result and step 9's moves, which the
    run's summary counts, and the junk files removed and archives opened,
    which Process archives' log line says."""

    nested: UnitExecutionResult
    compaction: list[CompactionStep]
    junk: int
    opened: int
    #: The files and folders whose names were not UTF-8, renamed to their
    #: reading (step 4), which the run's report names.
    names_read: list[dos_names.ReadName]


class InsideFails(Exception):
    """An archive inside the tree did not open: the whole arrival fails.
    Raised once every operation step 7 made has been handed on."""

    def __init__(self, result: UnitExecutionResult) -> None:
        super().__init__(result.error_detail)
        self.result = result


def _nothing(_op: ExecutionOp) -> None:
    return None


def shape(
    tree: Path,
    kinds: frozenset[junk.JunkKind],
    timeout_seconds: float,
    *,
    name: str,
    on_step: OnStep | None = None,
) -> Shaped:
    """Steps 3 to 9 on `tree`, in their order (the module's docstring).

    `kinds` are the library's junk kinds, none swept when empty; `name`
    is what a log line calls the tree; `timeout_seconds` is each archive
    inside's time. `on_step` is handed every step that changed something,
    as the run journals it. Raises InsideFails when an archive inside
    does not open."""
    step = on_step or _nothing

    make_tree_writable(tree)

    links = drop_symlinks(tree)
    if links:
        logger.warning("%s: removed %d symbolic link(s) it carried in - a model pack has no use for one", name, links)
        step(ExecutionOp("cleanup", tree, None, f"{links} symbolic link(s) removed"))

    names_read = read_names(tree, name, step)

    # One entry for the whole sweep, counts in the detail: a real
    # Finder-made pack carries ~1,500 of these, and the journal is
    # fsync'd per entry.
    stripped = strip_macos_metadata(tree)
    if not stripped.empty:
        step(ExecutionOp("cleanup", tree, None, stripped.describe()))

    removed = _sweep(tree, kinds, step)

    nested = extract_nested_archives(tree, timeout_seconds)
    for op in nested.operations:
        step(op)
    if not nested.success:
        raise InsideFails(nested)
    if nested.operations:
        names_read += read_names(tree, name, step)
        removed += _sweep(tree, kinds, step)

    compaction = compact_destination(tree)
    for moved in compaction:
        step(ExecutionOp("compact", moved.collapsed_dir, moved.into))
    # Where each renamed file is now: a folder moved up took it along.
    names_read = [
        dos_names.ReadName(_moved(done.old, compaction), _moved(done.new, compaction), done.code_page)
        for done in names_read
    ]

    return Shaped(
        nested, compaction, removed, sum(1 for op in nested.operations if op.op == "extract"), names_read
    )


def _moved(path: Path, compaction: list[CompactionStep]) -> Path:
    """`path` after step 9's moves, each a folder's contents moved up."""
    for moved in compaction:
        try:
            path = moved.into / path.relative_to(moved.collapsed_dir)
        except ValueError:
            continue
    return path


def read_names(tree: Path, name: str, step: OnStep | None = None) -> list[dos_names.ReadName]:
    """Step 4's second half, each renaming journaled and logged. Process
    archives reads with it what it pulls out of each archive, a copy's as
    well as one it opens."""
    step = step or _nothing
    renamed = dos_names.read_names(tree)
    for done in renamed:
        was, now = done.words(tree)
        logger.info("%s: %s was not UTF-8, read in code page %s as %s", name, was, done.code_page, now)
        step(ExecutionOp("relabel", done.old, done.new, f"its name was not UTF-8: read in code page {done.code_page}"))
    return renamed


def name_files(tree: Path, *, on_step: OnStep | None = None) -> None:
    """Steps 10 and 11 on `tree`, once `shape` has run: each file gets the name
    its bytes call for, here in `stl_tmp`, so the pack arrives right and its
    models are models from the start - after the move it would be a rename
    inside the library and a row to take back (architecture.md, "Mislabeled
    files").

    A file without an extension is named by the Files without an extension
    page's rules (lost_extensions.name_in_tree); one whose bytes contradict its
    extension is renamed (mislabeled), a non-model holding a model or an archive
    too, a taken name taking ` (2)`. A copy of the file beside it under the new
    name is deleted instead: its twin arrives. One the tool cannot fix is logged
    and left."""
    step = on_step or _nothing
    for named in lost_extensions.name_in_tree(tree):
        if named.removed:
            step(ExecutionOp("cleanup", named.old, None, f"no extension, the same file as {named.new.name} beside it"))
        else:
            step(ExecutionOp("relabel", named.old, named.new, f"no extension: {named.kind.what}"))
    for item in mislabeled.find_in_tree(tree):
        if not item.fixable:
            logger.info("left alone: %s", item.describe())
        elif item.copy:
            if mislabeled.remove_copy(item):
                same = f"{item.what}, the same file as {item.target.name} beside it"
                step(ExecutionOp("cleanup", item.path, None, same))
        elif mislabeled.rename(item):
            step(ExecutionOp("relabel", item.path, item.target, item.kind))


def pictures_carried_in(tree: Path) -> list[str]:
    """Step 12: every file under an `_img_` folder of `tree`, as POSIX
    paths relative to it, a link never - the author's pictures, which
    the caller records in pack_original_images so the backfill never
    overwrites them and no removal takes them for this tool's previews.
    `_img_` is this tool's own preview folder, but an archive can carry
    one in, and original data beats generated data; this is the only
    moment the two can be told apart.

    A third walk of a tree still warm in `stl_tmp`, which finds nothing
    for all but a handful of packs: of one library's 1,185,027 files,
    one was under an `_img_` folder."""
    found = []
    for img_dir in [tree / IMG_FOLDER_NAME, *tree.rglob(f"*/{IMG_FOLDER_NAME}")]:
        if not img_dir.is_dir():
            continue
        for path in sorted(img_dir.rglob("*")):
            if path.is_file() and not path.is_symlink():
                found.append(path.relative_to(tree).as_posix())
    return found


def _sweep(tree: Path, kinds: frozenset[junk.JunkKind], step: OnStep) -> int:
    """The junk of `kinds` out of the tree, one step for the sweep; the
    files it removed."""
    if not kinds:
        return 0
    swept = junk.sweep_tree(tree, kinds)
    if not swept.empty:
        step(ExecutionOp("cleanup", tree, None, swept.describe()))
    return sum(swept.removed.values())
