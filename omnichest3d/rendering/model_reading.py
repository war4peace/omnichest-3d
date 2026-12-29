"""What the check job reads of one model file, drawing nothing
(execution/model_checks.py).

The verdict is the one its renderer makes when the backfill draws it
(rendering/integrity.py), so a file is judged the same whoever reads it:

- **An STL**: a binary one a chunk of records at a time, so a file of
  any size is read in bounded memory; a text one for its whole facets.
- **An OBJ**: its lines, as to draw it.
- **A 3MF**: its zip alone, as the backfill judges one it draws from the
  picture it carries - its meshes are judged only when they are read to
  draw it, and reading them costs 25 times the file.
- **A Blender file**: its run of blocks, as the backfill judges every one
  it draws - a step over each block, or a read of a compressed one to its
  end, in a few hundred kilobytes of memory.

With it, what says that a thumbnail drawn by an old version shows part of
the model: a binary STL holding believable records past its header's
count, and a text STL holding several solids.

Runs in the job's spawn worker, so a file that takes a reader's memory
or crashes it costs that worker, never the server.
"""

from __future__ import annotations

from pathlib import Path
from typing import NamedTuple

from omnichest3d.rendering.integrity import Verdict, judge_blend
from omnichest3d.rendering.obj_thumbnail import read_obj_for_its_verdict
from omnichest3d.rendering.stl_thumbnail import read_stl_for_its_verdict
from omnichest3d.rendering.threemf_mesh import verdict_of

#: The formats the rule judges (integrity.py): every other one's
#: readers' failures are no evidence of damage.
CHECKED_EXTS = ("stl", "obj", "3mf", "blend")


class Reading(NamedTuple):
    """A file's verdict - None when it could not be judged - and whether
    a thumbnail drawn by an old version shows part of it."""

    verdict: Verdict | None
    past_count: bool = False
    several_solids: bool = False


def read_model(path: str, ext: str) -> Reading:
    """One file, judged as its renderer judges it. Never raises: a file
    that cannot be read is Reading(None)."""
    target = Path(path)
    ext = ext.lower()
    if ext == "stl":
        stl = read_stl_for_its_verdict(target)
        return Reading(stl.verdict, stl.past_count, stl.several_solids)
    if ext == "obj":
        return Reading(read_obj_for_its_verdict(target))
    if ext == "3mf":
        return Reading(verdict_of(target))
    if ext == "blend":
        return Reading(judge_blend(target))
    return Reading(None)
