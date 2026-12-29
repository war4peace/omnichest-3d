"""Files whose extension contradicts their own bytes, and giving them
the name they should have had (architecture.md, "Mislabeled files").

A PNG image named `.stl` needs no converting - the bytes are already a valid
PNG, and Pillow opens it without complaint. What is wrong is the four
characters after the dot, so this renames and never re-encodes: lossless,
reversible by hand, and it cannot lose a pixel.

WHY IT IS WORTH DOING AT ALL. A `.stl` holding a PNG is not inert. It gets a
`models` row, so it is counted as part of the library, offered in the pack
view, exported in a zip as a model, and attempted by every thumbnail
backfill forever. One library carried 328 of them - 325 web-store preview
cards (36x36 to 1024x1024) that one vendor shipped with mangled extensions,
plus 3 Photoshop documents in a folder whose name promises a sculpture.
Renamed, they become what they are: pictures beside the models, and the
phantom model rows go away.

ONE RULE SET, TWO PLACES. The rule is content_kinds.called_for, asked by
both, and by the content index as it hashes each file.

* `find_in_tree` runs at INTAKE, over the extracted tree in `stl_tmp`
  before it moves to `stl_out` (execution/runner.py). That is the
  cheapest possible place: `stl_tmp` is scratch, the rename happens
  before `scan_pack` ever looks, so the pack lands in the library
  already correct and no `models` row is ever written for a picture.
* What is already filed is renamed from each library's extensions page
  (execution/wrong_extensions.py), from what the content index recorded of
  every file's bytes. One library held 19,547 pictures named `.stl`.

WHAT IT REFUSES TO DO, which is most of the safety:

* Only a CONCLUSIVE signature counts (>= 3 bytes). `file_kind` documents
  why: an STL headed "BMW chassis" starts with BMP's whole two-byte
  signature, and a rename driven off that would destroy a real model.
* An image must DECODE, not merely start with the right eight bytes. A
  truncated PNG called `.png` is a different lie from a truncated PNG
  called `.stl`, and only the first one looks trustworthy.
* A target that already exists is never overwritten. A name taken
  leaves the file alone, or, on the way in, takes ` (2)` (below).
* A picture under another picture's name keeps it, because programs open a
  picture whatever its extension says; every other file with a wrong
  extension gets the right one (content_kinds.called_for). A PNG named
  `.jpg` keeps its name; an STL named `.3mf` and a RAR named `.zip` do not.
  An extension the rule does not know is never renamed from, a format with
  more than one name keeps any of them (a `.lyt` holds a `.lys`'s bytes),
  and a format that is a zip by its own definition - a `.3mf`, a Lychee
  `.lys`, a `.sl1` - holds a zip's bytes rightly, a 3MF's among them. An
  archive wearing a `.stl` is renamed too: as `.zip` it is at least an
  archive to every other check.

A non-model holding a model or an archive is asked too: a `.url` file was
once a zip holding an STL. What the bytes are is told by
content_kinds.what_it_holds: a binary STL by its size first, then
file_kind's signatures, then the reader that names a file without an
extension, which knows a 3MF by its listing.

A NAME TAKEN takes ` (2)` on the way in (find_in_tree), as a file
without an extension does, and the same bytes already beside it under
the new name is a copy, deleted in stl_tmp: its twin arrives.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from omnichest3d import content_kinds
from omnichest3d.content_kinds import (  # noqa: F401 - the rule, asked here by name
    PLAIN_MODEL_EXTS,
    TYPED_EXTS,
    called_for,
)
from omnichest3d.content_kinds import ext_of as _ext
from omnichest3d.macos_metadata import is_macos_metadata_path

logger = logging.getLogger(__name__)

#: Kinds whose bytes we insist on being able to decode before renaming.
#: A PDF has no decoder here and does not need one - "%PDF" is four
#: bytes and appears in nothing else this library holds.
_MUST_DECODE = {"PNG image", "JPEG image", "GIF image", "Photoshop document"}

@dataclass(frozen=True)
class Mislabeled:
    """One file whose name and contents disagree.

    `target` is None exactly when `blocked` is set - the two are the two
    halves of "can this be fixed", and keeping them together is what
    lets one report list the fixable and the refused side by side
    instead of silently dropping the second kind.
    """

    path: Path
    relative_path: str
    kind: str
    target: Path | None = None
    blocked: str = ""
    #: The same bytes are already beside it under `target`: it is a copy,
    #: deleted rather than renamed (find_in_tree, on the way in).
    copy: bool = False

    @property
    def fixable(self) -> bool:
        return self.target is not None

    @property
    def what(self) -> str:
        """The kind with its article: `a PNG image`, `a zip archive`."""
        return self.kind if self.kind.startswith(("a ", "an ")) else f"a {self.kind}"

    def describe(self) -> str:
        if self.copy:
            return f"{self.relative_path} is {self.what}, the same file as {self.target.name} beside it"
        if self.target is not None:
            return f"{self.relative_path} is {self.what} → {self.target.name}"
        return f"{self.relative_path} is {self.what}, left alone: {self.blocked}"


def inspect(path: Path, relative_path: str, *, taken: set[str] | None = None) -> Mislabeled | None:
    """Whether this file's bytes contradict its extension, and what to
    do about it. None when there is nothing to say - which is the
    overwhelmingly common answer and is why this is one read of the
    file's first bytes before anything else happens.

    `taken`, the case-folded names in its folder no new name may take,
    is what the way in passes: a taken name then takes ` (2)`, and the
    same bytes already under the new name make this file a copy.
    Without it a taken name leaves the file alone.
    """
    if _ext(path.name) not in TYPED_EXTS:
        return None
    if is_macos_metadata_path(path):
        return None
    try:
        head = content_kinds.read_head(path)
        size = path.stat().st_size
    except OSError:
        return None
    verdict = called_for(path.name, head, size, path)
    if verdict is None:
        return None
    kind, suffix = verdict
    if not suffix:
        # Recognised, deliberately not renamed - an archive, or anything
        # whose signature is too short to bet a filename on.
        return Mislabeled(
            path=path,
            relative_path=relative_path,
            kind=kind,
            blocked="this tool does not rename a file of that kind",
        )
    if kind in _MUST_DECODE and not decodes(path):
        return Mislabeled(
            path=path,
            relative_path=relative_path,
            kind=kind,
            blocked=f"the bytes start like a {kind} but will not open as one",
        )

    target = path.with_suffix(suffix)
    if taken is None:
        if target.exists():
            return Mislabeled(
                path=path,
                relative_path=relative_path,
                kind=kind,
                blocked=f"{target.name} already exists",
            )
        return Mislabeled(path=path, relative_path=relative_path, kind=kind, target=target)
    if target.name.casefold() in taken:
        twin = _beside(path.parent, target.name)
        if twin is not None and content_kinds.same_bytes(path, twin):
            return Mislabeled(path=path, relative_path=relative_path, kind=kind, target=twin, copy=True)
        target = _free(path.parent, path.stem, suffix, taken)
    return Mislabeled(path=path, relative_path=relative_path, kind=kind, target=target)


def _beside(folder: Path, name: str) -> Path | None:
    """The regular file in `folder` whose name is `name` case folded, as
    a Windows computer would open it, or None."""
    try:
        for entry in os.scandir(folder):
            if entry.name.casefold() == name.casefold() and entry.is_file(follow_symlinks=False):
                return Path(entry.path)
    except OSError:
        return None
    return None


def _free(folder: Path, stem: str, suffix: str, taken: set[str]) -> Path:
    """`stem (2)suffix`, `stem (3)suffix` and on: the first name `taken`
    does not hold, as lost_extensions.new_name numbers one."""
    number = 2
    while f"{stem} ({number}){suffix}".casefold() in taken:
        number += 1
    return folder / f"{stem} ({number}){suffix}"


def decodes(path: Path) -> bool:
    """Pillow's opinion, which is a stronger statement than the first
    eight bytes. Never raises: anything that goes wrong here is a "no",
    and the caller reports it as a refusal rather than a failure."""
    try:
        with Image.open(path) as image:
            image.verify()
        return True
    except Exception:  # noqa: BLE001 - every failure means the same thing
        return False


def find_in_tree(root: Path) -> list[Mislabeled]:
    """Every mislabeled file under `root`, fixable or not.

    Used at intake over the `stl_tmp` tree. It reads the leading bytes
    of every file with a model's or a plain kind's extension, which
    sounds expensive and is not: the read is from a page the extractor
    has just written, and the alternative is discovering the same thing
    later over NFS.

    A new name taken in its folder, case folded, takes ` (2)` - and so
    does one another file here has just been given - and a file whose
    bytes are already beside it under the new name is a copy
    (`Mislabeled.copy`), for the caller to delete with remove_copy().
    """
    found: list[Mislabeled] = []
    taken: dict[Path, set[str]] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if path.parent not in taken:
            try:
                taken[path.parent] = {name.casefold() for name in os.listdir(path.parent)}
            except OSError:
                taken[path.parent] = set()
        item = inspect(path, str(path.relative_to(root)), taken=taken[path.parent])
        if item is not None:
            if item.target is not None and not item.copy:
                taken[path.parent].add(item.target.name.casefold())
            found.append(item)
    return found


def remove_copy(item: Mislabeled) -> bool:
    """Deletes a copy find_in_tree found - in stl_tmp, never a library -
    when it is still the same bytes as the file beside it. Whether it
    went."""
    if not item.copy or item.target is None or not content_kinds.same_bytes(item.path, item.target):
        return False
    item.path.unlink()
    logger.info("deleted %s: %s, the same file as %s beside it", item.path.name, item.what, item.target.name)
    return True


def rename(item: Mislabeled) -> bool:
    """Performs one rename, returning whether it happened.

    `os.replace` is deliberately NOT used: it would overwrite a file
    that appeared between `inspect` and here, and in this directory that
    file is somebody's model. Path.rename on POSIX has the same
    overwriting behaviour, so the check is re-done here rather than
    trusted from inspect time.
    """
    if item.target is None or item.copy or item.target.exists():
        return False
    item.path.rename(item.target)
    logger.info("renamed %s to %s (it is %s)", item.path.name, item.target.name, item.what)
    return True
