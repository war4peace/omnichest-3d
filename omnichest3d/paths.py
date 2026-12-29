"""Containment guard for filesystem operations that could otherwise act on
a share root instead of a folder inside it (architecture.md, "Collision
avoidance").

The operations this protects - rmtree, rename, copytree, unlink - are all
harmless when pointed at a pack folder and catastrophic when pointed at
`stl_tmp`, `stl_out` or `stl_dl` itself. There is a route to exactly that:
a display name that sanitizes to the empty string makes `root /
folder_name` equal to `root`, and one that sanitizes to ".." makes it the
root's PARENT, which may hold every share. That specific route is closed
in planning/destination.py; this is the second line of defence, so a
future naming rule cannot reopen it.

`is_relative_to` alone is not enough, which is why this helper exists at
all: it answers True for `path == root`, and that is precisely the case
being guarded against here.
"""

from __future__ import annotations

from pathlib import Path

from omnichest3d.constants import UNSORTED_CATEGORY_NAME


def ensure_within(path: Path, root: Path, *, action: str, root_label: str) -> Path:
    """Returns `path` resolved, or raises RuntimeError if it is not
    STRICTLY beneath `root` - equality with the root is a failure, not a
    pass. Both sides are resolved first, so a symlink cannot be used to
    step outside the root either."""
    resolved = Path(path).resolve()
    resolved_root = Path(root).resolve()
    if resolved == resolved_root or not resolved.is_relative_to(resolved_root):
        raise RuntimeError(
            f"refusing to {action} {resolved}, which is not contained under {root_label} {resolved_root}"
        )
    return resolved


# A pack folder is <library>/<category>/<pack> and nothing else, in
# every library: execution/reconcile.py's iter_pack_dirs walks exactly
# that shape, and planning/destination.py writes exactly that shape.
# Measured on one library: all 246 pack rows are at this depth and none
# resolve outside the root.
PACK_DEPTH_BELOW_STL_OUT = 2


def category_of_pack_path(stl_out_path: str | Path) -> str:
    """The category folder a pack sits in, which is its parent's name.

    Derived rather than stored anywhere else, and derived HERE rather
    than at each of the three sites that insert a packs row, because
    `packs.category` is a read model of the path and the two must never
    be able to disagree. One function, three callers, nothing to pass
    wrong (library_db, "Schema & what writes to it").

    Correct only because PACK_DEPTH_BELOW_STL_OUT is an invariant rather
    than a convention - a pack is always exactly one level inside its
    category, so the parent is always the category and never the root
    of the library it is in. The three places that enforce that shape are named above.
    """
    return Path(stl_out_path).parent.name


def is_unsorted(category: str) -> bool:
    """Whether the category is `_UNSORTED`, the folder of the packs without
    one, in any case."""
    return category.lower() == UNSORTED_CATEGORY_NAME.lower()


def category_key(category: str) -> str:
    """The name as the database compares two categories (NOCASE): A to Z
    made small, and no other letter. Two folders with one key are one
    category to every page."""
    return "".join(letter.lower() if letter.isascii() else letter for letter in category)


def pack_folder_within_library(stl_out_path: str | Path, stl_out_root: Path, *, action: str) -> Path:
    """The containment guard for anything that acts on a whole pack folder - Delete Pack and
    the pack merge (architecture.md, "Merging several packs into one").

    ensure_within alone is NOT enough here, and the reason is written down in
    execution/reconcile.py's iter_pack_dirs: a CATEGORY folder is strictly beneath its
    library's root, so it passes ensure_within - and deleting the library's _UNSORTED folder
    is deleting every pack in it in one click. `stl_out_root` is the root of the pack's own
    library (`library_folders.folder_of`), never the default's. The depth check is what
    refuses that.

    ensure_within still does the rest of the work: it refuses the root
    itself (is_relative_to answers True for path == root, which is
    exactly the case being guarded) and resolves both sides, so a symlink
    inside the library cannot point out of it.

    Lives here rather than in the WebUI's admin routes, where it was first
    written, because the merge needs the identical check on four folders
    at once. Two callers deciding separately what "a pack folder" means
    is how one of them ends up moving a category.

    Raises RuntimeError, matching ensure_within, so the caller has one
    thing to catch and one message to show.
    """
    resolved = ensure_within(Path(stl_out_path), stl_out_root, action=action, root_label="its library")
    depth = len(resolved.relative_to(Path(stl_out_root).resolve()).parts)
    if depth != PACK_DEPTH_BELOW_STL_OUT:
        raise RuntimeError(
            f"refusing to {action} {resolved}: a pack folder sits {PACK_DEPTH_BELOW_STL_OUT} "
            f"levels below its library's root, this is {depth}"
        )
    return resolved
