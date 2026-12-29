"""The pictures and clips beside a download, put into a pack the library
already has: one whose new files are added to it (runner._add_to_pack),
and one deleted as the archive that pack was made from, by a run or by
Delete now.

**Every picture is in the pack before it leaves the download folder**.
The approval to delete the archive rests on the archive: its bytes are
the ones the pack was made from. A picture beside it has no such tie, and
would be deleted with the archive whether the pack holds it or not. So
its bytes are looked for in the pack by SHA-256, and one the pack lacks
is copied in, named after the pack, as a picture that arrives beside a
new pack's archive is.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from omnichest3d import library_db, library_folders
from omnichest3d.discovery.models import IntakeUnit, SourceFile
from omnichest3d.execution import content_index, future_dates
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.reconcile import refresh_pack
from omnichest3d.naming.marketing_strings import MarketingStringDB
from omnichest3d.paths import pack_folder_within_library
from omnichest3d.rendering import file_kind

logger = logging.getLogger(__name__)


def unique_destination(dest_dir: Path, filename: str) -> Path:
    """Disambiguates a same-named file already sitting in dest_dir: a
    picture copied into a pack beside one of the same name. Same
    "counter suffix" pattern already used by
    execution/nested_archives.py's _target_subfolder."""
    candidate = dest_dir / filename
    if not candidate.exists():
        return candidate
    stem, suffix = Path(filename).stem, Path(filename).suffix
    n = 2
    while True:
        candidate = dest_dir / f"{stem} ({n}){suffix}"
        if not candidate.exists():
            return candidate
        n += 1


def honest_suffix(source: SourceFile) -> str:
    """The extension a picture or clip from stl_dl takes in its pack: its
    format's, read from its first bytes (file_kind.true_suffix), else the
    one it arrived with. The one rule for the three ways one goes in:
    beside its archive, put with a download by "Cover of…", and as a pack
    set's cover."""
    honest = file_kind.true_suffix(file_kind.sniff(source.path, conclusive_only=True))
    return honest or Path(source.name).suffix


def held_by_hash(conn: sqlite3.Connection, pack_id: int, pack_dir: Path) -> dict[bytes, list[str]]:
    """Each SHA-256 the pack holds now and the files that have it: its
    index, re-read where it has fallen behind."""
    scan = scan_pack(pack_dir)
    content_index.index_pack(conn, pack_id, pack_dir, scan=scan)
    held: dict[bytes, list[str]] = {}
    for row in content_index.current_rows(conn, pack_id, scan):
        held.setdefault(row.sha256, []).append(row.relative_path)
    return held


@dataclass
class PicturesIn:
    #: Each picture copied into the pack, with its size.
    added: list[tuple[Path, int]] = field(default_factory=list)
    #: How many of them went beside a different file as "name (2)".
    beside: int = 0
    #: How many the pack held already.
    held: int = 0

    def describe(self) -> str:
        """What became of them, for the run's note and Delete now's."""
        added, total = len(self.added), len(self.added) + self.held
        if not total:
            return ""
        if not added:
            what = "the picture" if total == 1 else f"the {total} pictures and videos"
            return f"the pack already had {what} beside the archive"
        if added == total:
            return (
                "the picture beside the archive was added to the pack"
                if total == 1
                else f"the {total} pictures and videos beside the archive were added to the pack"
            )
        return (
            f"{added} of the {total} pictures and videos beside the archive {'was' if added == 1 else 'were'} "
            "added to the pack, which already had the rest"
        )


def copy_in_the_lacking(
    unit: IntakeUnit,
    pack_dir: Path,
    held: dict[bytes, list[str]],
    *,
    copy: Callable[[Path, Path], None],
) -> PicturesIn:
    """Copy into the pack each picture and clip beside `unit` whose bytes
    are not in `held` (held_by_hash), which then has them. `copy` copies
    one to its place in the pack (library_moves.copy_in), and writes it
    down where the caller keeps its record."""
    done = PicturesIn()
    for sidecar in (*unit.cover_images, *unit.cover_videos):
        source = sidecar.file
        _crc, digest, read = content_index.hash_file(source.path)
        if digest in held:
            done.held += 1
            continue
        wanted = pack_dir / f"{pack_dir.name}{honest_suffix(source)}"
        final = unique_destination(pack_dir, wanted.name)
        copy(source.path, final)
        done.added.append((final, read))
        done.beside += final != wanted
        held.setdefault(digest, []).append(final.name)
    return done


def see_them_in_the_pack(
    conn: sqlite3.Connection,
    unit: IntakeUnit,
    pack_id: int,
    marketing_db: MarketingStringDB,
    *,
    copy: Callable[[Path, Path], None],
) -> PicturesIn:
    """Every picture and clip beside `unit` in the pack, by its bytes, so
    that the download can be deleted: what the pack lacks is copied in,
    and its records brought up to date. Raises RuntimeError with the
    reason when one cannot be, and then nothing may be deleted."""
    if not unit.cover_images and not unit.cover_videos:
        return PicturesIn()
    pack = library_db.get_pack(conn, pack_id)
    if pack is None:
        raise RuntimeError("the pack is no longer in the library")
    pack_dir = Path(pack["stl_out_path"])
    if not pack_dir.is_dir():
        raise RuntimeError(f"the pack “{pack['display_name']}” is no longer at {pack_dir}")
    library = library_folders.library_of(conn, pack)
    pack_folder_within_library(pack_dir, library.path, action="add pictures to")
    held = held_by_hash(conn, pack_id, pack_dir)
    if any(
        content_index.hash_file(sidecar.file.path)[1] not in held
        for sidecar in (*unit.cover_images, *unit.cover_videos)
    ):
        library_folders.refuse_writes(conn, library, "added to")
    done = copy_in_the_lacking(unit, pack_dir, held, copy=copy)
    if not done.added:
        return done
    try:
        # A date in the future set back before the index reads it, as any
        # file a run adds to a pack.
        future_dates.set_back_joining(
            conn, pack_id, [path for path, _size in done.added], accepted_at=pack["accepted_at"]
        )
        refresh_pack(conn, pack_id, pack_dir, marketing_db)
    except Exception:  # noqa: BLE001 - the pictures are in; the records are a reading's to catch up
        logger.exception("added pictures to %s but could not update its records; a reading will", pack_dir)
    return done
