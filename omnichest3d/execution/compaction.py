"""Naming rule 4's single-child-chain compaction: a directory containing
exactly one child subdirectory and zero files gets collapsed into its
parent, repeated until stable.

An earlier bash prototype of this project set its "did anything change
this pass" flag inside a
`find | while read` pipeline, which bash runs in a subshell — the flag
never propagated back, breaking the pass-until-stable termination logic.
A plain Python `while True`/`break` loop in a single scope has no
analogue of that bug: the loop variable and the collapsed-this-pass flag
live in the same frame the whole time.

Draining only_child's items directly to their final names in dest_dir
(rather than via a staging rename first) has a real self-collision bug,
found by running against real downloads: if only_child's OWN name
matches the name of one of ITS children (a genuine
"NAME/NAME/NAME/files" triple-self-named wrapper, as one real archive in
the dataset turned out to have), moving that child to
dest_dir/only_child.name races against only_child itself still occupying
that exact path (it isn't rmdir'd until the whole drain finishes) — the
move sees the target already exists as a directory, recurses the item
back inside only_child instead of up to dest_dir, and a later item in
the same drain then collides for real ("Destination path ... already
exists"). Renaming only_child to a random staging name before draining
it avoids this entirely, since the staging name can never collide with
any of its own children's names.

The drain goes through omnichest3d/copying.py rather than shutil
directly. This looks like a same-directory move that can only ever be a
rename, but an Unraid user share spans physical disks and raises EXDEV
for exactly this - already confirmed real, and recorded in
execution/dispatch.py's make_tree_writable. On that fallback the
underlying move copies and then deletes the source, and it lets a delete
failure propagate as a hard error, which would fail the whole unit.
Removing copy_file_range removes the thing that made that delete fail.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path

from omnichest3d.copying import move


@dataclass(frozen=True)
class CompactionStep:
    collapsed_dir: Path
    into: Path


def compact_destination(dest_dir: Path) -> list[CompactionStep]:
    steps: list[CompactionStep] = []
    while True:
        entries = list(dest_dir.iterdir())
        subdirs = [e for e in entries if e.is_dir()]
        files = [e for e in entries if e.is_file()]
        if len(subdirs) != 1 or files:
            break

        only_child = subdirs[0]
        staging = dest_dir / f".compacting-{uuid.uuid4().hex}"
        only_child.rename(staging)
        for item in list(staging.iterdir()):
            move(item, dest_dir / item.name)
        staging.rmdir()
        steps.append(CompactionStep(collapsed_dir=only_child, into=dest_dir))

    return steps
