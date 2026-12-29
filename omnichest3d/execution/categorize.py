"""Moving a fully extracted, compacted `stl_tmp` folder into its final
place in `stl_out`. The only module that ever writes into `stl_out`.

**A cross-share copy is staged and then renamed**. `stl_tmp` and
`stl_out` are separate NFS shares here, so the move is a copy followed by
a delete rather than a rename - and `copy_tree` continues past a file it
cannot copy, raising the collected list at the end. A copy that hit
ENOSPC or a dropped mount on file three of five therefore used to leave
files one, two, four and five sitting under the real pack name, where
reconcile adopted them as a complete pack. The copy now lands in a
dot-prefixed `.<pack>.partial` folder beside the destination and is
renamed into place only when it is whole: the visible half of the
operation is a single rename within one share, and a failure removes the
staged folder and leaves the library as it was.

**Not `shutil.move`.** It treats the source cleanup as part of the
operation, so a failure to remove the source after a successful copy
propagates as a hard error - and the caller then marks a unit FAILED
whose content is already correctly in `stl_out`, untracked. Here the
copy is the correctness-critical half and the cleanup is best-effort,
logged rather than raised. It is retried once, as a safety net for a
handle held open outside this process; a source that survives both
attempts is logged, because "the delete did not happen and nobody was
told" is the outcome the determinism requirement rules out.

The copy goes through `omnichest3d/copying.py`, which does not use
`copy_file_range`, so it leaves none of the `.fuse_hidden*` artifacts
that would make that cleanup fail.

The collision check lives in `execution/runner.py` with the rest of the
per-unit orchestration; the containment check does not - see
`categorize_into_stl_out` below.
"""

from __future__ import annotations

import logging
import os
import shutil
from collections.abc import Callable
from pathlib import Path

from omnichest3d import library_permissions
from omnichest3d.copying import copy_tree
from omnichest3d.execution import library_moves
from omnichest3d.paths import ensure_within

logger = logging.getLogger(__name__)

#: The staged folder's name is the pack's own with a dot in front and
#: `.partial` behind - nine bytes more, against a 255-byte component cap
#: (library_moves.MAX_COMPONENT_BYTES). A pack name close to the cap is
#: trimmed rather than refused: this folder is transient, nothing ever
#: reads its name, and the rename that ends the copy restores the real
#: one.
_STAGING_PREFIX = "."
_STAGING_SUFFIX = ".partial"


class PlaceTaken(RuntimeError):
    """A folder is at the pack's place in the library, not this call's
    work: there before it began, or made while the pack was copied, which
    takes minutes. It is left as it is, and so is the pack in stl_tmp."""

    def __init__(self, place: Path) -> None:
        super().__init__(f"refusing to categorize into {place} - it already exists")


def staging_path(stl_out_dest: Path) -> Path:
    """Where a cross-share copy of `stl_out_dest` is assembled.

    Dot-prefixed on purpose, and that is the whole reason this is safe
    to leave behind for a moment: execution/reconcile.py's _is_skippable
    skips a dot-prefixed folder, so a copy in flight is never adopted as
    a pack even if the process dies mid-way through it.
    """
    budget = library_moves.MAX_COMPONENT_BYTES - len(
        (_STAGING_PREFIX + _STAGING_SUFFIX).encode("utf-8")
    )
    trimmed = stl_out_dest.name.encode("utf-8")[:budget].decode("utf-8", "ignore")
    return stl_out_dest.parent / f"{_STAGING_PREFIX}{trimmed}{_STAGING_SUFFIX}"


def categorize_into_stl_out(
    stl_tmp_dest: Path,
    stl_out_dest: Path,
    *,
    stl_tmp_root: Path,
    stl_out_root: Path,
    config_path: Path,
    staging: Callable[[Path], None],
    landed: Callable[[], None],
) -> None:
    """`staging` is told the staged folder's name before a copy into it
    begins, and `landed` that the pack has its place, before what is left
    in stl_tmp is removed: for the run's journal, whose tidy-up takes back
    either."""
    # Both roots are required, not optional, so this guard cannot be
    # forgotten at a call site: every operation below - rename, copytree,
    # rmtree - is harmless on a pack folder and catastrophic on a share
    # root. Pointed at the stl_tmp root this would move the ENTIRE scratch
    # share into the library and then rmtree it; pointed at the stl_out
    # root it would bury the library inside itself. A real route
    # to exactly that, a display name sanitizing to the empty string, is
    # closed at source in planning/destination.py - this is the second
    # line of defense. Raising is right here rather than
    # degrading: execution/runner.py already catches per-unit exceptions,
    # so this costs one FAILED unit and the batch continues.
    ensure_within(stl_tmp_dest, stl_tmp_root, action="categorize", root_label="stl_tmp root")
    ensure_within(stl_out_dest, stl_out_root, action="categorize into", root_label="its library")

    # The runner checks this before extracting anything and skips the
    # unit when it holds; this is the same second line of defence the
    # containment checks above are.
    if stl_out_dest.exists():
        raise PlaceTaken(stl_out_dest)

    # Everything that enters the library leaves here with the library's
    # modes (architecture.md, "Library permissions"). Again, even though
    # make_tree_writable already set them after extraction: a sidecar
    # copied in since then carries the mode it had in stl_dl. Before the
    # move, so the rename and the copy both carry the result with them
    # and nothing half-arrived is ever visible at the wrong mode.
    library_permissions.apply_tree(stl_tmp_dest)
    library_permissions.make_dirs(stl_out_dest.parent)
    try:
        stl_tmp_dest.rename(stl_out_dest)
    except OSError:
        pass  # likely cross-device (stl_tmp/stl_out are separate shares) - fall back to copy+cleanup
    else:
        landed()
        return

    staged = staging_path(stl_out_dest)
    if staged.exists():
        # Only this function ever creates this name, and only while a
        # copy is in flight, so one that is already here belongs to an
        # attempt that died mid-copy - a killed process, a machine that
        # went down. It is not a pack and never was one, and what it
        # holds is a prefix of what is about to be copied again. It also
        # has to go for the retry to run at all, since copy_tree will not
        # write into a directory that exists.
        logger.warning("removing a staged copy left behind by an interrupted run: %s", staged)
        shutil.rmtree(staged, ignore_errors=True)
    staging(staged)
    whole = False
    try:
        copy_tree(stl_tmp_dest, staged)
        whole = True
        # Within one share, so this is the atomic rename in every case
        # but Unraid's split-disk one, which library_moves.move already
        # covers for the folder-movers.
        library_moves.move(staged, stl_out_dest, config_path)
    except BaseException as exc:
        # Only what this call made is removed, which keeps the library as
        # it was: a half pack left at the real name is invisible, with no
        # row and no cover, and reconcile would adopt it as complete. The
        # staged folder is this call's own. What is at stl_out_dest is so
        # once the staged one, whole, has become it; until then it is
        # somebody else's, made since the check above.
        became_it = whole and not os.path.lexists(staged)
        shutil.rmtree(stl_out_dest if became_it else staged, ignore_errors=True)
        if whole and not became_it and isinstance(exc, OSError) and os.path.lexists(stl_out_dest):
            raise PlaceTaken(stl_out_dest) from exc
        raise
    landed()
    shutil.rmtree(stl_tmp_dest, ignore_errors=True)
    if stl_tmp_dest.exists():
        # Reaching here at all means something other than
        # copy_file_range is holding the source - see the module
        # docstring. Still best-effort, and still not fatal: the content
        # is already safely in stl_out, so raising would mark a
        # successful unit FAILED.
        shutil.rmtree(stl_tmp_dest, ignore_errors=True)
        if stl_tmp_dest.exists():
            logger.warning(
                "copied %s into %s but could not remove the source; the run "
                "tries again at its end",
                stl_tmp_dest,
                stl_out_dest,
            )
