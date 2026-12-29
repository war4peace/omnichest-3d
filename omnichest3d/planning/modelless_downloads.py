"""A download holding no model, and what its library's option does with
it.

A pack holding no model is deleted, listed or kept, by an option per
library, on its Junk page (execution/junk.py). Runs apply the library's
options to what they bring in, so a new pack never needs cleaning later.

**Judged from what the pre-check already lists** (planning/
unit_contents.py): an archive's own listing, or the files of a folder,
and the pictures beside it. No model among them, and the library's
option is *Delete them*: a download holding only pictures, documents,
videos, programs and junk is planned to be deleted rather than imported
- the same test the Junk page puts a pack holding no model to
(junk.keeps_it()). One holding anything else, or nothing known, is
imported as it always was. The run deletes it only once the extracted
download agrees (execution/runner.py).

**Nothing is said of a download holding an archive**, nor of one holding
a file that lost its extension: the run opens the one and names the other
by its content, so either may be a model the listing cannot show.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from omnichest3d import library_folders
from omnichest3d.constants import ARCHIVE_EXTS
from omnichest3d.discovery.models import IntakeUnit
from omnichest3d.execution import junk
from omnichest3d.planning.content_verdict import is_model_path, strip_wrappers
from omnichest3d.planning.unit_contents import unit_contents
from omnichest3d.report.models import HoldsNoModel

#: How many of its files the pre-check names.
PATHS_SHOWN = 6


def _lacks_extension(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return "." not in name and name.lower() not in ("ds_store", "_ds_store")


def _is_archive(path: str) -> bool:
    """An archive the run opens: the test execution/nested_archives.py
    puts every file of an extracted download to."""
    return Path(path).suffix.lstrip(".").lower() in ARCHIVE_EXTS


def judge(
    unit: IntakeUnit, conn: sqlite3.Connection, library: library_folders.LibraryFolder | None
) -> HoldsNoModel | None:
    """What `unit` is when it holds no model, as `library` would file it,
    or None: it holds a model, its contents are not known, or it holds
    nothing at all."""
    if library is None:
        return None
    contents = unit_contents(unit, conn)
    if contents is None or not contents.entries:
        return None
    files = [*contents.entries, *contents.sidecars]
    if any(is_model_path(f.relative_path) for f in files):
        return None
    # Nor is one holding a sliced print job: not a model, never junk.
    if junk.holds_a_print_file(f.relative_path for f in files):
        return None
    # A file whose name lost its extension may be a model: the run names
    # it by its content (execution/lost_extensions.py), which a listing
    # cannot show. Nothing is said of a download holding one.
    if any(_lacks_extension(f.relative_path) for f in files):
        return None
    # Nor one holding an archive: the run opens it
    # (execution/nested_archives.py), and what is in it is not listed
    # here.
    if any(_is_archive(f.relative_path) for f in files):
        return None
    holds, _ = junk.what_it_holds((f.relative_path, f.size_bytes) for f in files)
    others = junk.keeps_it((f.relative_path, f.size_bytes) for f in files)
    option = junk.modelless_of(library)
    # The folder every file is in is the download's own name: said once.
    paths = strip_wrappers([f.relative_path for f in contents.entries])
    paths += [f.relative_path for f in contents.sidecars]
    return HoldsNoModel(
        library_id=library.id,
        library=library.label,
        option=option.value,
        holds=holds,
        paths=tuple(paths[:PATHS_SHOWN]),
        files=len(files),
        goes=option is junk.Modelless.DELETE and not others,
    )
