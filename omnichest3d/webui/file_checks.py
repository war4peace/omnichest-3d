"""Whether the server can read a library file, asked before anything is
done with it (architecture.md, "Library permissions").

Shared by the downloads in routes_library.py, which answer a problem with
its HTTP status, and by routes_open.py, which says it in a sentence
instead of sending a helper after a file the server itself cannot read.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

from omnichest3d import access_problems

MISSING = "File missing on disk"


@dataclass(frozen=True)
class FileProblem:
    status: int
    message: str


def readable_file(path: Path) -> tuple[os.stat_result | None, FileProblem | None]:
    """The file's stat, or what is wrong with it.

    Absent, or not a regular file, is a 404. Anything else is logged with
    its reason and is a 403 for a permission refusal - what Apache and
    nginx answer for a file their own process may not read - or a 500 for
    any other I/O error.
    """
    try:
        st = path.stat()
    except OSError as exc:
        error = exc
    else:
        if not stat.S_ISREG(st.st_mode):
            return None, FileProblem(404, MISSING)
        error = access_problems.open_error(path)
        if error is None:
            return st, None
    if access_problems.is_absent(error):
        return None, FileProblem(404, MISSING)
    reason = access_problems.report(path, error, doing="read")
    return None, FileProblem(
        403 if access_problems.is_refused(error) else 500,
        f"The server cannot read this file: {reason}",
    )
