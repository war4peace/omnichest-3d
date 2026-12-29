"""The pre-check's destination collision check (architecture.md
"Collision avoidance"): checked at the pack's folder in the library
itself, not per file, so a colliding intake unit is skipped whole rather
than partially merged.

This is a pure existence check, deliberately unaware of content -
planning/library_match.py's check_already_in_library is what tells a
genuine collision apart from "this content is already in the library"
(architecture.md, "Content signatures").

stl_out is the permanent library location, so an empty folder there
could be something a person made on purpose (a category placeholder),
never something safe to assume is garbage and delete: the check only
reads.

The pack's folder name in stl_tmp is not checked: a run extracts into a
folder of its own, where no other name is in the way.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class CollisionResult:
    checked: bool
    collides: bool
    reason: str = ""


def check_stl_out_collision(destination_path: Path) -> CollisionResult:
    exists = destination_path.exists()
    return CollisionResult(checked=True, collides=exists)
