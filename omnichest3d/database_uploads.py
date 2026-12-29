"""A copy of the database uploaded from the admin's computer: Import.

The upload is read as it arrives into a folder of its own in the backup
folder, `omnichest3d-upload-<date>-<time>.partial/` - never `/tmp`,
which on the development box is memory - holding `omnichest3d.db`, and
`thumbnails.db` when it brought the pictures. A `.db` is written there
as it is; a `.zip` is written there and unpacked, taking those two names
and nothing else, then removed. Then it is checked as any copy is
(database_restore.check_copy), and refused and deleted when it does not
pass.

**It is no kept copy until it is restored.** Its name ends `.partial`,
so the listing passes over it and the next copy made removes one left
behind (database_copies._remove_partials); Discard removes it at once.
Restored, it becomes a kept copy like the others, *Imported*.

**Its removal is in the deletions log**, as every deletion is: a line
before naming the upload, its file's name and its size, and who pressed
Discard or whose upload was refused; each file in it; and a line after.
"""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import zipfile
from datetime import datetime
from pathlib import Path

from omnichest3d import appdata, database_copies, database_restore
from omnichest3d.config import Config

_PREFIX = "omnichest3d-upload-"
_SUFFIX = ".partial"
_NOTE = "upload.json"
_TOKEN = re.compile(r"^\d{8}-\d{6}(-\d+)?$")
_ZIP_MEMBERS = {database_copies.LIBRARY_FILE, database_copies.PICTURES_FILE}


class UploadRefused(Exception):
    """Why an upload is not a copy that can be restored."""


def folder_of(config: Config, token: str) -> Path | None:
    """The upload's folder, for a token that names one, or None."""
    if not _TOKEN.match(token):
        return None
    folder = config.backup_path / f"{_PREFIX}{token}{_SUFFIX}"
    return folder if folder.is_dir() else None


def new_folder(config: Config, filename: str) -> tuple[str, Path]:
    """A folder for one upload, and the token that names it."""
    config.backup_path.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    token, n = stamp, 2
    while (config.backup_path / f"{_PREFIX}{token}{_SUFFIX}").exists():
        token, n = f"{stamp}-{n}", n + 1
    folder = config.backup_path / f"{_PREFIX}{token}{_SUFFIX}"
    folder.mkdir()
    (folder / _NOTE).write_text(json.dumps({"filename": filename}), encoding="utf-8")
    return token, folder


def landing(folder: Path) -> Path:
    """Where the uploaded bytes are written as they arrive."""
    return folder / "upload"


def finish(folder: Path, who: str, config_path: Path) -> None:
    """The bytes arrived: a database or a zip of one, checked. Raises
    UploadRefused, the folder removed in `who`'s name, when it is neither
    or fails."""
    raw = landing(folder)
    try:
        with open(raw, "rb") as fh:
            head = fh.read(16)
        if head.startswith(b"SQLite format 3\x00"):
            raw.rename(folder / database_copies.LIBRARY_FILE)
        elif head.startswith(b"PK\x03\x04"):
            _unpack(raw, folder)
            raw.unlink()
        else:
            raise UploadRefused("The file is neither a database nor a zip of one.")
        library = folder / database_copies.LIBRARY_FILE
        pictures = folder / database_copies.PICTURES_FILE
        refused = database_restore.check_copy(library, pictures if pictures.is_file() else None)
        if refused is not None:
            # Said of what the admin uploaded, not of the names it was
            # stored under.
            names = ((database_copies.LIBRARY_FILE, "The file"), (database_copies.PICTURES_FILE, "Its pictures"))
            for stored, said in names:
                if refused.startswith(f"{stored} "):
                    refused = said + refused[len(stored):]
            raise UploadRefused(refused)
    except UploadRefused as refused:
        discard_folder(folder, who=who, why=f"refused: {refused}", config_path=config_path)
        raise
    except (OSError, zipfile.BadZipFile) as exc:
        unread = f"The file could not be read: {exc}."
        discard_folder(folder, who=who, why=f"refused: {unread}", config_path=config_path)
        raise UploadRefused(unread) from None


def _unpack(raw: Path, folder: Path) -> None:
    """The zip's two files written beside it, when they fit.

    The route asked for room for the upload twice over, which a stored
    zip unpacks into; a deflated database unpacks to three times its zip
    and more, on the disk where the databases live, which no job may
    fill. So the sizes the zip gives its files are asked of the room
    left, before a byte is written. zipfile reads no more of a file than
    the size it is given."""
    with zipfile.ZipFile(raw) as zf:
        sizes = {info.filename: info.file_size for info in zf.infolist() if not info.is_dir()}
        names = set(sizes)
        if database_copies.LIBRARY_FILE not in names or names - _ZIP_MEMBERS:
            raise UploadRefused(
                "A zip must hold omnichest3d.db, and thumbnails.db if it has the pictures, and nothing else."
            )
        unpacked = sum(sizes.values())
        free = database_copies.free_in(folder)
        if free - unpacked < appdata.DATA_FLOOR_MIN_BYTES:
            raise UploadRefused(
                f"Not enough room in the backup folder to unpack the zip: it holds "
                f"{appdata.size_said(unpacked)}, and {appdata.size_said(free)} is free there."
            )
        for name in names:
            with zf.open(name) as source, open(folder / name, "wb") as target:
                shutil.copyfileobj(source, target, 1024 * 1024)


def as_copy(config: Config, token: str) -> database_copies.KeptCopy | None:
    """The upload as the restore confirmation shows a copy."""
    folder = folder_of(config, token)
    if folder is None or not (folder / database_copies.LIBRARY_FILE).is_file():
        return None
    library = folder / database_copies.LIBRARY_FILE
    pictures = folder / database_copies.PICTURES_FILE
    taken = database_copies._read_meta(library, "backup_taken_at")
    return database_copies.KeptCopy(
        name=filename_of(folder),
        path=folder,
        taken=datetime.fromisoformat(taken).timestamp() if taken else library.stat().st_mtime,
        size_bytes=sum(p.stat().st_size for p in (library, pictures) if p.is_file()),
        library_file=library,
        pictures_file=pictures if pictures.is_file() else None,
        made_by="imported",
    )


def filename_of(folder: Path) -> str:
    try:
        return json.loads((folder / _NOTE).read_text(encoding="utf-8"))["filename"]
    except (OSError, ValueError, KeyError):
        return "the uploaded file"


def keep(config: Config, token: str) -> database_copies.KeptCopy:
    """The upload made a kept copy, *Imported*, under a copy's own name,
    to be restored like any other."""
    folder = folder_of(config, token)
    if folder is None:
        raise UploadRefused("The upload is no longer there: upload the file again.")
    library = folder / database_copies.LIBRARY_FILE
    pictures = folder / database_copies.PICTURES_FILE
    database_copies._write_meta(library, "copy_made_by", "imported")
    name = database_copies._free_name(config.backup_path, database_copies.copy_name(), pictures.is_file())
    if pictures.is_file():
        (folder / _NOTE).unlink(missing_ok=True)
        final = config.backup_path / name
        folder.rename(final)
    else:
        final = config.backup_path / f"{name}.db"
        library.rename(final)
        # Only its note is left: nothing of the upload is deleted. A folder
        # that will not go is an unfinished upload the next copy removes.
        (folder / _NOTE).unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            folder.rmdir()
    kept = database_copies.copy_named(config, final.name)
    if kept is None:
        raise UploadRefused("The upload could not be kept among the backups.")
    return kept


def discard(config: Config, token: str, who: str) -> None:
    """The upload removed, as `who` pressed Discard."""
    folder = folder_of(config, token)
    if folder is not None:
        discard_folder(folder, who=who, why="Discard the upload", config_path=config.config_path)


def discard_folder(folder: Path, *, who: str, why: str, config_path: Path) -> None:
    """The upload's folder deleted through the deletions log, as every
    deletion is (deletions.deleting). A failure is said there and never
    raised: the next copy removes what is left."""
    from omnichest3d import deletions

    try:
        size = appdata.size_said(sum(p.stat().st_size for p in folder.rglob("*") if p.is_file()))
    except OSError:
        size = "its size unread"
    what = f"the upload {folder} ({filename_of(folder)}, {size})"
    with deletions.deleting(who, folder.parent, str(folder.parent), what, why, config_path=config_path) as going:
        going.tree(folder.name)
