"""Data model for discovered intake units.

See architecture.md, "Intake units" for the definition of an intake
unit, for the grouping of loose files by their stem (rule 6 in
scanner.py) and for the duplicate pair, an archive beside its own folder.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path


class IntakeKind(Enum):
    SINGLE_ARCHIVE = "single_archive"
    MULTIPART_ARCHIVE_GROUP = "multipart_archive_group"
    LOOSE_FILE_GROUP = "loose_file_group"  # rule 6 stem grouping (incl. lone loose model files)
    LOOSE_DIRECTORY = "loose_directory"  # pre-existing top-level dir, no matching archive
    DUPLICATE_PAIR = "duplicate_pair"  # loose dir + same-named archive (real case in survey)
    ORPHAN = "orphan"  # rule 1: unrecognized loose file -> _review


class ArchiveConvention(Enum):
    NONE = "none"
    PART_N_RAR = "part_n_rar"
    DASH_DASH_NNN = "dash_dash_nnn"
    SEVEN_Z_NATIVE = "seven_z_native"
    CLASSIC_RNN = "classic_rnn"
    SPLIT_ZIP = "split_zip"

    @property
    def expected_start(self) -> int:
        """The part number a complete group of this convention must start
        at. Classic sidecar volumes' base .rar file is assigned the
        sentinel -1 so it sorts before .r00/.r01 without colliding with
        them (see discovery/multipart.py).

        A naive "are present numbers contiguous" check is not sufficient:
        a lone partNN.rar file is trivially "contiguous" with itself.
        Real stl_dl data confirmed this (WARDEN - LORELAS...part09.rar,
        only part 9 present, parts 1-8 missing) — the sequence must also
        start here.

        SPLIT_ZIP starts at 0, which is the sentinel its `.zip` volume
        gets. PKZIP writes the LAST volume of a spanned set as `.zip` -
        it holds the central directory - with the earlier ones as `.z01`,
        `.z02`. Numbering it 0 does two jobs at once: it sorts first, so
        `parts[0]` is the volume 7-Zip is documented to be opened at, and
        its absence shows up as `missing_numbers == (0,)`, which is the
        one kind of incompleteness this convention can still be processed
        through. See only_the_final_volume_is_missing below.
        """
        if self is ArchiveConvention.CLASSIC_RNN:
            return -1
        return 0 if self is ArchiveConvention.SPLIT_ZIP else 1


@dataclass(frozen=True)
class SourceFile:
    name: str
    path: Path
    size_bytes: int
    ext: str  # lowercased, no dot
    is_dir: bool = False
    #: Its date when the scan listed it, and what a folder held then: how
    #: many files, their bytes together and their newest date. A run files
    #: only a download that is still what Prepare listed
    #: (planning/prepared_list.py).
    mtime_ns: int = 0
    contents: tuple[int, int, int] | None = None
    #: What its first bytes say it is when its name has no extension -
    #: "a zip archive", `ext` then the kind's - or "". It is not renamed
    #: for this in stl_dl.
    named_by: str = ""
    #: What it was called in stl_dl, each byte that was not UTF-8 as
    #: `\xNN`, before a pre-check renamed it to `name`, its reading in
    #: `code_page` (planning/download_names.py); "" for a name that was
    #: always UTF-8.
    read_from: str = ""
    code_page: str = ""
    #: Why the set of volumes its name puts it in is none, in the files'
    #: own words (discovery/volume_sets.py); "" for a file no such set was
    #: made of.
    apart: str = ""


@dataclass(frozen=True)
class MultipartGroup:
    convention: ArchiveConvention
    base_name: str  # pre-sanitization inferred title
    parts: tuple[SourceFile, ...]  # sorted by part number
    part_numbers: tuple[int, ...]
    is_complete: bool
    missing_numbers: tuple[int, ...]
    # True when this group exists because the archives' own RAR headers
    # said they were volumes of a set, rather than because their names
    # matched a convention (discovery/scanner.py's
    # _recover_header_confirmed_rar_volumes). Recorded so the pre-check
    # can say WHY files whose names look unrelated were grouped - the
    # operator is being told that two things they see as separate
    # downloads are one archive, and "the file says so itself" is the
    # only answer that justifies it.
    header_confirmed: bool = False
    # True when the parts' own names do not lead unrar from one volume to
    # the next: unrar finds volume 2 by counting up the last number in the
    # name it was handed, so `Name.rar` and `Name (2).rar` - or two names
    # with nothing in common - cannot be followed. Everything that asks
    # unrar to cross a volume boundary then hands it links named
    # `<name>.partN.rar` instead (execution/volume_links.py). Nothing in
    # stl_dl is renamed.
    needs_volume_links: bool = False
    # Why these files were joined into one set, in the pre-check's words,
    # when their names do not say so on their own: the evidence the files
    # gave, since the operator is being told that downloads they see as
    # separate are one archive.
    joined_because: str = ""

    @property
    def only_the_final_volume_is_missing(self) -> bool:
        """A spanned zip whose `.zip` volume is gone, and nothing else.

        Incomplete, and still worth extracting - which is true of no other
        convention here and is why this is a property rather than a
        general rule. Measured against a real 4 GB spanned set on the
        library share whose `.zip` had been deleted years ago: `7z x` on
        its `.z01` recovered **201 of 201 files, 3.8 GB**, failing only on
        the single file that ran into the volume that is gone. Reproduced
        on a synthetic set built with `zip -s`, same shape.

        Any OTHER gap - a missing `.z02` in the middle - is not this, and
        stays needs-attention: the bytes of everything after the hole are
        genuinely unreadable, rather than just the tail.
        """
        return self.convention is ArchiveConvention.SPLIT_ZIP and self.missing_numbers == (0,)


def _unit_id(sources: tuple[SourceFile, ...]) -> str:
    """Provisional stable key for a future 'already handled' manifest.
    Based on sorted source filenames only (not full paths or mtimes,
    since NFS mtimes can be noisy and paths change once files move).
    """
    joined = "\n".join(sorted(s.name for s in sources))
    return hashlib.sha1(joined.encode("utf-8")).hexdigest()


def unit_id_of(sources: tuple[SourceFile, ...]) -> str:
    """The unit_id a unit made of exactly these sources has - asked of a
    loose file before it is a unit, to find out whether a person has
    already said where it belongs (discovery/scanner.py)."""
    return _unit_id(sources)


def unit_id_of_name(name: str) -> str:
    """The unit_id one file named `name` has as a unit of its own - asked
    by a run of the volumes of a joined set once they are gone
    (execution/runner.py)."""
    return hashlib.sha1(name.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Sidecar:
    """One file that arrived beside an archive, and how confident the
    claim is.

    `normalised` records whether the two names matched exactly or only
    through the naming chain (discovery/scanner.py's second pass). Kept
    on the record rather than re-derived by the reporter, because it is
    decided in the scanner: a reporter that worked it out again from the
    two names would go on printing "matched exactly" the day the first
    pass's rule changed. The pre-check says which, because an exact stem
    match is a fact about two filenames and a normalised one is an
    inference.
    """

    file: SourceFile
    normalised: bool = False
    #: Matched as the unit's name - or one of its volumes' - plus a short
    #: tag: a second picture named `…part1a.jpg` beside `…part1.jpg`
    #: (discovery/scanner.py's third pass). An inference like
    #: `normalised`, and said the same way.
    tagged: bool = False
    #: Attached because the operator said so - the "Cover of…" choice on
    #: a picture no pass could place (planning/cover_choices.py). Not an
    #: inference at all.
    by_hand: bool = False
    #: Attached because its name fits this download, as a picture told
    #: only by its bytes, its name saying no picture. An inference,
    #: shown beside the pictures added by hand, its box set to this
    #: download, so the admin can move it or take it back
    #: (discovery/scanner._suggested_places).
    suggested: bool = False


@dataclass(frozen=True)
class IntakeUnit:
    kind: IntakeKind
    display_name: str  # raw source-derived name, pre-sanitization
    sources: tuple[SourceFile, ...]
    multipart: MultipartGroup | None = None
    # Every image downloaded beside this unit's archive, in filename
    # order; the first is the one a cover is taken from (architecture.md,
    # "Pack covers"). Deliberately its own field and NOT part of
    # `sources`, which is load-bearing rather than tidy - five things
    # read `sources` positionally or wholesale and every one of them
    # would change meaning:
    #
    #   * execution/runner.py deletes EVERY source after a successful
    #     accept, while execution/dispatch.py's SINGLE_ARCHIVE branch
    #     only ever handles sources[0] - so an appended cover would be
    #     deleted from stl_dl without ever having been copied;
    #   * _unit_id below hashes the sorted source NAMES, so a unit's
    #     identity would change the day an image landed beside it;
    #   * execution/signatures.hash_source concatenates the source bytes;
    #   * planning/freespace.py and report/render.py read sources[0];
    #   * planning/duplicate_verification.py slices sources[1:].
    #
    # They are not counted in total_size_bytes either, for a reason that
    # is specific rather than pedantic: freespace multiplies that figure
    # by the archive's expansion ratio, and an image is copied, not
    # expanded. The smallest real unit in the backlog is a 44 kB zip
    # with a 95 kB jpg beside it.
    #
    # **A TUPLE, not one file**. It held exactly one until a real archive
    # arrived with two pictures beside it and the second was binned as an
    # ORPHAN, which goes into no pack - the outcome discovery/scanner.py's
    # pairing exists to prevent, reached from one file further along.
    # Every picture that arrived with an archive now travels into its
    # pack.
    cover_images: tuple[Sidecar, ...] = ()
    # The VIDEOS downloaded beside the same archive, which can become the
    # pack's cover through a rendered poster frame (architecture.md,
    # "Pack covers"). Their own field for every reason cover_images is,
    # and excluded from total_size_bytes for the same one - they are
    # copied, not expanded.
    #
    # A unit can carry both kinds, and when it does every one of them is
    # copied into the pack. Only the cover CHOICE prefers a video, and
    # that preference is a default an admin can reverse - which works
    # only while the image it would fall back to is still there.
    #
    # **Which list a file lands in is decided by its BYTES**: one real
    # vendor serves an MP4 named `.gif`, and an extension is not
    # evidence. See discovery/scanner.py's `_sidecar_kinds`.
    cover_videos: tuple[Sidecar, ...] = ()
    total_size_bytes: int = 0
    unit_id: str = field(default="")

    def __post_init__(self) -> None:
        if not self.unit_id:
            object.__setattr__(self, "unit_id", _unit_id(self.sources))
