"""Names that are not UTF-8, read in the DOS code page they were written
in, on the way into the library.

A zip whose entries do not carry the UTF-8 mark names them in the code
page of the DOS or Windows machine that made it - the zip specification
says IBM PC code page 437; Windows writes its own OEM code page, 850 in
Western Europe and Brazil - and RAR 4 stores the same when it has no
Unicode name. `unzip` writes those bytes to the disk as they are.
An Unraid share refuses a name such as `Xadrez coloca\\x87\\xc6o das
pe\\x87as.png` - `[Errno 5] Input/output error` - and the whole download
would fail. A library reading leaves such a name out (access_problems); a download is read here
instead, in `stl_tmp`, before anything is moved. A download's own name is
read the same way, in `stl_dl`, before a pre-check or a run scans it
(planning/download_names.py).

Every name is read whole in one code page: 850 when that gives more
letters of the Latin alphabet than 437 does - 437 reads 850's `ã` as
`╞`, a box-drawing character, so that byte decides it - and 437
otherwise, the specification's own. Both code pages give a character for
every byte, so no byte is lost. A name taken already gets ` (2)`.

**A zip's own Unicode name comes before any code page**, and nothing here
reads it: the tools already do. Info-ZIP's zip and 7-Zip write a Unicode
Path extra field (0x7075) beside a legacy name, the name in UTF-8 and the
CRC-32 of the legacy name it stands for. Where the checksum matches,
`unzip`, under the tools' UTF-8 locale (archive_tools.TOOL_LOCALE),
writes that name, and Python's `zipfile` lists it
(`ZipInfo._decodeExtra`, in the 3.14 the tool requires), so a Russian
`Голова.stl` stored in code page 866 arrives as `Голова.stl`, the
pre-check and a partial extraction name it so, and it is never read here.
A field whose checksum names another name is passed over by both, and the
legacy name is read in 850 or 437 like any other. No other code page is
guessed.
"""

from __future__ import annotations

import os
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from omnichest3d.access_problems import shown


def read_name(raw: bytes) -> tuple[str, str]:
    """A name's bytes as text, and the code page they were read in."""
    as_437, as_850 = raw.decode("cp437"), raw.decode("cp850")
    if _latin_letters(as_850) > _latin_letters(as_437):
        return as_850, "850"
    return as_437, "437"


def _latin_letters(text: str) -> int:
    return sum(1 for ch in text if ord(ch) > 0x7F and unicodedata.name(ch, "").startswith("LATIN"))


@dataclass(frozen=True)
class ReadName:
    """One file or folder renamed: where it was and where it is now,
    under the same folder, and the code page its name was read in."""

    old: Path
    new: Path
    code_page: str

    def words(self, tree: Path) -> tuple[str, str]:
        """(what it was called, what it is called), inside `tree`, the
        first with each byte that was not UTF-8 as `\\xNN`."""
        return shown(str(self.old.relative_to(tree))), str(self.new.relative_to(tree))


def read_names(tree: Path) -> list[ReadName]:
    """Every file and folder under `tree` whose name is not UTF-8,
    renamed to its reading. Top down, so what is in a folder is named
    under the folder's new name. Links are not followed; the arrival has
    dropped them before this."""
    renamed: list[ReadName] = []
    for dirpath, dirnames, filenames in os.walk(os.fsencode(tree)):
        for raw in sorted(filenames):
            if not is_utf8(raw):
                renamed.append(rename(dirpath, raw))
        for index, raw in enumerate(dirnames):
            if not is_utf8(raw):
                done = rename(dirpath, raw)
                renamed.append(done)
                dirnames[index] = os.fsencode(done.new.name)
    return renamed


def is_utf8(raw: bytes) -> bool:
    """Whether a name's bytes are UTF-8."""
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def rename(folder: bytes, raw: bytes) -> ReadName:
    """`raw`, in `folder`, renamed to its reading, or to the reading and
    ` (2)` when another has that name already. Raises the OSError of a
    rename the folder refuses."""
    text, page = read_name(raw)
    old = os.path.join(folder, raw)
    new = os.path.join(folder, os.fsencode(text))
    if os.path.lexists(new):
        stem, dot, ext = text.rpartition(".")
        stem, ext = (stem, f".{ext}") if dot and stem and not os.path.isdir(old) else (text, "")
        n = 2
        while os.path.lexists(new := os.path.join(folder, os.fsencode(f"{stem} ({n}){ext}"))):
            n += 1
    os.rename(old, new)
    return ReadName(Path(os.fsdecode(old)), Path(os.fsdecode(new)), page)
