"""The step for names a Windows computer cannot open (its frame): the
folders and files in the library's packs whose names a Windows computer
cannot open, each with the name it would get (execution/windows_names.py).
Explorer reached them only under mangled 8.3 names, and the helper could not
open the models below them at all.

Drawn from the last look's record: reading every path took three seconds at
a library of 1.2 million files on every open. Its renames are made in the
request, holding the library's lock - seconds at one library's 45 names, as
a pack's rename is - and the packs it renamed in are worked out again for
the record, so the step lists what is left."""

from __future__ import annotations

import json

from omnichest3d.execution import windows_names as windows_names_mod
from omnichest3d.execution.windows_names import rename_for_windows
from omnichest3d.library_folders import FolderState
from omnichest3d.webui import cleanup
from omnichest3d.webui.cleanup_frame import Found, Job, StepPage, StepRequest


def context(sr: StepRequest, state: FolderState) -> Found:
    """The last look's list, and what Rename them renames: what this step
    shows, and nothing else, however the library has changed by the time
    it is pressed."""
    record = windows_names_mod.load(sr.config.config_path, sr.library)
    listing = windows_names_mod.listing_of(record) if record is not None else None
    line = cleanup.windows_line(listing)
    return Found(
        listing.looked_at if listing is not None else None,
        line,
        {
            "listing": listing,
            "windows_line": line,
            "shown": json.dumps([[r.pack_id, r.old] for r in listing.to_rename]) if listing else "[]",
            "result": None,
        },
    )


def look(sr: StepRequest) -> Job:
    """Work out the list again. It only reads, and holds no lock."""
    config, library = sr.config, sr.library
    return Job(
        work=lambda cancel: windows_names_mod.look_for_windows_names(config, library.id, cancel=cancel),
    )


def act_in_request(sr: StepRequest, shown: str):
    """Rename what the step showed (`shown`, its JSON), and work the packs
    it renamed in out again for the record."""
    try:
        chosen = {(int(pack_id), str(old)) for pack_id, old in json.loads(shown)}
    except ValueError, TypeError:
        chosen = set()
    result = rename_for_windows(sr.conn, sr.config, sr.library, chosen, sr.who)
    windows_names_mod.look_again_at(sr.config.config_path, sr.conn, sr.library, {pack_id for pack_id, _old in chosen})
    return result


PAGE = StepPage(
    cleanup.STEP["windows_names"],
    "partials/windows_names_body.html",
    context,
    look,
    act_in_request=act_in_request,
    act_path="",
)
