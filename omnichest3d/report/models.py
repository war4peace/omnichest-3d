"""Data model for a dry-run report, and (phase 2+) a real-run report."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path

from omnichest3d.constants import UNSORTED_CATEGORY_NAME

from omnichest3d.discovery.models import IntakeKind, IntakeUnit


class NeedsAttentionReason(Enum):
    INCOMPLETE_MULTIPART_GROUP = "incomplete_multipart_group"
    UNRECOGNIZED_FORMAT = "unrecognized_format"
    FOLDER_ARCHIVE_DUPLICATE = "folder_archive_duplicate"
    # Raised by a run only: another unit of the same run left a folder of
    # this name in the run's own folder.
    DESTINATION_COLLISION_STL_TMP = "destination_collision_stl_tmp"
    DESTINATION_COLLISION_STL_OUT = "destination_collision_stl_out"
    DUPLICATE_NAME_IN_BATCH = "duplicate_name_in_batch"
    ALREADY_IN_LIBRARY = "already_in_library"
    INSUFFICIENT_FREE_SPACE = "insufficient_free_space"
    EXTRACTION_FAILURE = "extraction_failure"
    EXTRACTION_TIMEOUT = "extraction_timeout"
    # Two states of one situation - a source that has not finished
    # arriving - kept apart because the operator's next move differs and
    # neither is a problem with the file itself. Both leave every source
    # untouched.
    #
    # STILL_BEING_WRITTEN: it changed while the pre-check watched it.
    # INCOMPLETE_ARCHIVE: it did not, and its own end marker is missing.
    # The second is the common one here, and is NOT a synonym for
    # "damaged": Telegram holds a queued download unchanged for 30+
    # minutes at a time, so a file nothing is currently writing to is
    # very often one that will be finished later (see
    # planning/completeness.py).
    STILL_BEING_WRITTEN = "still_being_written"
    INCOMPLETE_ARCHIVE = "incomplete_archive"
    # The only reason here that is not a fact about the unit at all - it
    # says the operator stopped the run before it got this far. Kept in
    # this enum anyway, rather than as a separate outcome, because
    # everything downstream already knows how to carry, badge and
    # describe a reason, and a unit carrying this one is in exactly the
    # state every other skip leaves its unit in: untouched.
    RUN_CANCELLED = "run_cancelled"
    # The operator said this archive is part of a pack made of several
    # (planning/pack_sets.py), and the rest of that pack is not ready.
    # Like RUN_CANCELLED, not a fact about the unit itself: the unit is
    # fine and is held back only so the pack it belongs to is created
    # whole, once. Every source stays exactly where it is.
    PACK_SET_INCOMPLETE = "pack_set_incomplete"
    # This .rar states in its own header that it is one volume of a
    # multi-volume set, and no sibling volumes could be identified for it
    # (discovery/scanner.py's _recover_header_confirmed_rar_volumes).
    # Never extracted on its own: `unrar` lists and extracts a lone
    # continuation volume happily, exit 0, reporting only the entries
    # whose headers happen to live in that volume - so the failure mode
    # is not an error the run would notice, it is a pack that looks
    # finished and is missing most of its content, with the source then
    # deleted. Measured on the real 3.000 GiB pair: volume 2 alone lists
    # 289 entries and 2.7 GB against the set's true 288 and 6.4 GB.
    UNGROUPED_RAR_VOLUME = "ungrouped_rar_volume"
    # Volumes that are not all of one set, most often two sets saved
    # under one name: a volume lists another file than the next one
    # starts in (discovery/volume_sets.py), or a run could not extract
    # the file that crosses from one into the next
    # (planning/volumes_apart.py). Every volume stays. Also a run's own
    # reason for a FAILED unit.
    VOLUMES_APART = "volumes_apart"
    # Checking this unit raised - a bug, or an archive tool answering in
    # a way nothing here expected. The unit is left exactly where it is
    # and the rest of the pre-check goes on; before this, one such unit
    # ended the pre-check for all of them.
    PRECHECK_ERROR = "precheck_error"
    # The program that reads this archive is not installed, so nothing
    # was read: not a fact about the file, and it will be true of every
    # archive of that kind until someone installs it. Everything else in
    # the batch is checked and run as usual.
    ARCHIVE_TOOL_MISSING = "archive_tool_missing"
    # The archive is encrypted, so nothing read it
    # - not a fact about how much of it arrived, and not something that
    # comes right by waiting, which is what "stops early" would have the
    # operator do.
    PASSWORD_PROTECTED = "password_protected"
    # Some of this download's model files are already in a pack, byte
    # for byte, and some of it is not. Nothing is done with it until the
    # operator says which it is: more of that pack, or a pack of its
    # own.
    OVERLAPS_A_PACK = "overlaps_a_pack"
    # The library chosen for this pack in the pre-check cannot be written now
    # - read-only, or not there. Held rather than filed somewhere else: a
    # pack cannot be moved to another library yet, so one filed in the wrong
    # one stays there.
    LIBRARY_NOT_WRITABLE = "library_not_writable"
    # A run result, never a pre-check hold: the download held no model,
    # only pictures, documents, videos and programs, and its library
    # deletes packs like that, so the run deleted it without importing it.
    # On the pre-check the download is planned, in a section of its own
    # (HoldsNoModel).
    HOLDS_NO_MODEL = "holds_no_model"


class UnitOutcome(Enum):
    PLANNED = "planned"
    NEEDS_ATTENTION = "needs_attention"


@dataclass(frozen=True)
class DestinationPlan:
    #: The pack's folder name, in stl_tmp and in the library alike. Its
    #: folder in stl_tmp is inside the folder of the run that makes it
    #: (runner._work_dir), which no plan made before the run can know.
    stl_tmp_folder_name: str
    stl_out_path: Path | None = None  # None only when destination resolution itself was skipped
    # True when the folder name is one the operator typed into the
    # pre-check (planning/name_overrides.py) rather than one the naming
    # chain produced. Recorded rather than inferred: "the name differs
    # from the source filename" is what the naming chain does all day,
    # so it cannot tell the two apart.
    hand_set: bool = False

    @property
    def category(self) -> str:
        """The category this destination files into - the folder the pack
        will sit in, and so its category by construction
        (architecture.md, "Categorization"). Read off the
        path rather than stored beside it, for the reason
        `packs.category` is: one fact, one place, and the path is the one
        the run actually acts on."""
        if self.stl_out_path is None:
            return UNSORTED_CATEGORY_NAME
        return self.stl_out_path.parent.name


@dataclass(frozen=True)
class LibraryOption:
    """One library a pre-check can file a new pack into, or names."""

    id: int
    label: str
    #: As configured, never resolved - as library_folders stores it.
    path: Path
    #: Why no new pack can be filed into it now, in library_folders.
    #: refusal()'s sentence; "" when one can.
    refusal: str = ""
    #: The same in a word or two, for a note under a cell: "read-only",
    #: "not there"; "" when it can be written.
    state: str = ""
    #: An admin holds its thumbnails: a pack filed into it waits for them,
    #: and the pre-check says so.
    thumbnails_held: bool = False


@dataclass(frozen=True)
class LibraryPlace:
    """Where one new pack goes (planning/library_choice.library_for), and
    what the pre-check's Library cell shows for it."""

    id: int
    label: str
    path: Path
    #: A choice saved in the pre-check is in force, rather than the
    #: library the rule starts on (planning/library_choice.py).
    chosen: bool = False
    #: Said under the cell: where the category already is, when that is
    #: not where the pack can go.
    note: str = ""
    #: The chosen library cannot be written now: its sentence, and the
    #: unit is held (LIBRARY_NOT_WRITABLE). "" when it can.
    refusal: str = ""
    #: Its thumbnails are held: the pack waits for them (LibraryOption).
    thumbnails_held: bool = False


@dataclass(frozen=True)
class PrecheckLibraries:
    """The libraries as one pre-check found them: which can take a new
    pack, which is the default, and which categories each holds. Kept with
    the report, so a cell edited later re-resolves against what the
    pre-check saw rather than asking every share again."""

    #: Every library not set aside, oldest first.
    every: tuple[LibraryOption, ...]
    default_id: int | None = None
    #: library id -> the categories its packs are in.
    categories: dict[int, frozenset[str]] = field(default_factory=dict)

    @property
    def offered(self) -> tuple[LibraryOption, ...]:
        """The libraries a new pack can go to: there, and writable."""
        return tuple(option for option in self.every if not option.refusal)

    @property
    def several(self) -> bool:
        """Whether there is a Library column at all: with one writable
        library there is nothing to choose."""
        return len(self.offered) > 1

    def option(self, library_id: int | None) -> LibraryOption | None:
        return next((option for option in self.every if option.id == library_id), None)

    @property
    def default(self) -> LibraryOption | None:
        """Where a new pack goes when nothing else says: the default
        library, or the first that can be written when it cannot."""
        chosen = self.option(self.default_id)
        if chosen is not None and not chosen.refusal:
            return chosen
        return next(iter(self.offered), chosen)

    def containing(self, path: Path | str) -> LibraryOption | None:
        """The library `path` is inside, compared as stored, the longest
        match winning (library_folders.containing)."""
        text = str(path)
        inside = [o for o in self.every if text.startswith(str(o.path).rstrip("/") + "/")]
        return max(inside, key=lambda o: len(str(o.path)), default=None)


@dataclass(frozen=True)
class SpaceEstimate:
    compressed_size_bytes: int
    expansion_ratio_used: float
    estimated_extracted_bytes: int
    # stl_tmp's real headroom above the configured floor - the SAME value
    # for every unit in a batch (see SequentialFreeSpaceGuard), not a
    # cumulative/decreasing figure.
    headroom_bytes: int
    sufficient: bool
    is_exact: bool = False
    # stl_out's headroom above the same floor, MINUS everything already
    # planned in this batch - so unlike the field above, this one does
    # decrease as the report is built. A unit's output stays in stl_out
    # permanently, so the batch's running total is what has to fit
    # there.
    stl_out_headroom_bytes: int = 0
    # Which share(s) the estimate did not fit under, in the order they
    # are checked. Empty exactly when `sufficient` is True. Recorded
    # rather than re-derived because "free up space" is useless advice
    # without naming the share to free it on.
    short_shares: tuple[str, ...] = ()
    # The library the unit lands in, which is the share "stl_out" in
    # short_shares stands for.
    library_label: str = "stl_out"


class ContentMatch(Enum):
    """What a download has in common with the library, by content
    (planning/content_verdict.py)."""

    #: Every file of it is in one pack: the same download again, or a
    #: pack that has more.
    CONTAINED = "contained"
    #: One pack holds at least one of its model files, and not all of it.
    #: Filler - bytes 3 or more packs hold - is not counted.
    OVERLAP = "overlap"
    #: No pack holds any of its model files. Pictures and documents alone
    #: do not count - a vendor's logo may be in many packs - and neither
    #: does filler.
    NOTHING_IN_COMMON = "nothing_in_common"


@dataclass(frozen=True)
class PackComparison:
    """One pack, compared with a download file by file, by size and
    CRC32. The counts are of the DOWNLOAD's files: `present`,
    `only_in_download` and `changed` add up to ContentVerdict.compared."""

    pack_id: int
    name: str
    stl_out_path: str
    category: str
    accepted_at: str
    #: The download's files this pack holds, wherever in it.
    present: int
    #: How many of `present` are model files, filler not counted - the
    #: number an overlap is decided on.
    present_models: int
    #: Files it does not hold, with nothing at the path each would land at.
    only_in_download: int
    #: Files it does not hold, where the pack has a DIFFERENT file at the
    #: path this one would land at (kept beside it as `name (2).ext`).
    changed: int
    #: How many files the pack's index holds in all.
    files_in_pack: int = 0
    #: How many of `present` are filler MODEL files: bytes 3 or more
    #: packs hold, so holding them says nothing about this pack.
    #: Pictures and documents never counted, filler or not.
    filler_models: int = 0
    #: The names of the model files counted in `present_models`, each
    #: once, sorted - what the note shows so the operator can judge.
    shared_models: tuple[str, ...] = ()


@dataclass(frozen=True)
class ContentVerdict:
    """A download compared with the library.

    Measured, not inferred: every figure is a count of files looked up in
    the content index by (size, CRC32), and the notes a pre-check writes
    from it (content_verdict.describe) say those counts and nothing
    stronger. CRC32 is enough to report and never enough to delete on:
    a run proves a CONTAINED download by SHA-256 before deleting it.
    """

    verdict: ContentMatch
    #: The download's files that were looked up: every one with a known
    #: checksum and at least one byte.
    compared: int
    #: How many of `compared` are model files.
    models: int
    #: Their size, together: what a run reads to prove a CONTAINED
    #: download, and so what its time budget scales with.
    compared_bytes: int = 0
    #: Files whose checksum is not known - unreadable, or changing while
    #: read. Any at all and the download is never CONTAINED.
    unknown: int = 0
    #: Zero-byte files, which hold nothing to compare.
    empty: int = 0
    #: The pack the verdict is about: the one holding most of the
    #: download's model files, then most of its files. None when no pack
    #: holds any of it.
    pack: PackComparison | None = None
    #: Every other pack with this download's folder name - the one at its
    #: destination, and any in other categories - compared too.
    named: tuple[PackComparison, ...] = ()
    #: The download's model files whose bytes 3 or more packs already hold
    #: - a distributor's filler or a vendor's stock part, evidence of no
    #: one pack - and their names, each once. Pictures and documents are
    #: set aside the same way but not listed: they never counted towards
    #: an overlap anyway.
    filler_models: int = 0
    filler_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class SameArchive:
    """The pack a download's archive is, byte for byte, the source of
    (planning/library_match.py) - when that is ALL that is known, because
    its files could not be found in that pack one by one: the pack was
    edited after it was made, or the download cannot be listed. A repeat,
    so skipped; never deleted by a run on its own, since nothing was
    proven file by file."""

    pack_id: int
    name: str
    stl_out_path: str


@dataclass(frozen=True)
class HoldsNoModel:
    """A download holding no model, and what its library's option for
    packs like that does with it (the option is the Junk page's,
    execution/junk.py)."""

    #: The library the pack would go to: its id, and its label.
    library_id: int
    library: str
    #: The option: "delete", "review" or "keep" (junk.Modelless).
    option: str
    #: What it holds, in words: "3 pictures, 1 document".
    holds: str
    #: Its files, by path, the first few.
    paths: tuple[str, ...]
    #: How many files it holds.
    files: int
    #: A run deletes it without importing it: the option is "delete" and
    #: it holds only pictures, documents, videos, programs and junk.
    goes: bool

    @property
    def note(self) -> str:
        """The row's note, for one a run imports: one it deletes has a
        section of its own."""
        if self.option == "keep":
            return f"This download holds no model, only {self.holds}. “{self.library}” keeps packs without a model."
        return (
            f"This download holds no model, only {self.holds}. The run imports the download, and the "
            f"Junk page of “{self.library}” lists the pack."
        )


@dataclass
class IntakeUnitPlan:
    unit: IntakeUnit
    outcome: UnitOutcome
    destination: DestinationPlan | None = None
    space_estimate: SpaceEstimate | None = None
    needs_attention_reasons: list[NeedsAttentionReason] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    # Populated during pre-check whenever a library_db connection was
    # available (planning/library_match.py) - threaded forward so a real
    # run doesn't have to re-hash the same archive a second time.
    source_hash: str | None = None
    # The pack this archive is to become part of, if the operator has
    # said it is one of several (planning/pack_sets.py). Empty for almost
    # every unit. Carried on the plan rather than looked up beside it so
    # the report is self-describing - the renderer, the JSON and the run
    # all read the same answer.
    pack_set: str = ""
    # The set this unit joins as its COVER rather than as one of the
    # folders in the pack (architecture.md,
    # "Pack sets"). A loose image belonging to a pack made of
    # several archives is named after none of them, so the pairing in
    # discovery/scanner.py cannot claim it and the operator says so in
    # the Pack set box instead. Empty for every other unit, including a
    # cover in a set that has no archive for it to join.
    cover_for: str = ""
    # Whether this unit's set MERGES - holds two or more archives, and so
    # becomes one pack under the set's name, filed and tagged on the set's
    # own row (PackSetPlan.category, .tags). A set of one archive and its
    # cover merges nothing: the archive builds its own pack, named by its
    # own Renamed box and filed by its own Category box. Stamped with
    # `pack_set`, by planning/dryrun.describe_pack_sets.
    set_merges: bool = False
    # The tags the operator typed into the pre-check, in the order they
    # were typed (planning/pack_tags.py). Carried on the plan for the
    # same reason `pack_set` is: the renderer, the JSON and the run all
    # read one answer rather than each looking the file up beside the
    # report and risking a different one.
    tags: list[str] = field(default_factory=list)
    # What the row says under its Category box when the category chosen
    # on it was renamed, and so cleared (planning/pack_categories.note).
    category_note: str = ""
    # What the download's own files say about how it prints: "resin" when
    # one of them is a resin slicer's project or a name says "supported"
    # (library_db.detect_resin_signal_from_names), None otherwise - there
    # is no FDM signal to find.
    found_technology: str | None = None
    # The print technology its pack gets, and what the pre-check's Tech
    # cell shows: the operator's choice (planning/pack_technologies.py)
    # where there is one, else what was found: what the cell shows is
    # what the pack gets. "resin", "fdm" or None.
    technology: str | None = None
    # What this download has in common with the library, by content.
    # None when it could not be compared: no database yet, a unit the
    # pre-check stopped at before resolving a destination, or one whose
    # contents cannot be listed.
    content_verdict: ContentVerdict | None = None
    # The pack this download's new files go INTO, when it overlaps one and
    # the operator chose "Add the new files"
    # (planning/overlap_choices.py). Set only on a PLANNED unit; it
    # becomes no pack of its own.
    adds_to: PackComparison | None = None
    # The pack whose source archive this download is, when that match is
    # all there is (SameArchive). None for every other download, including
    # one CONTAINED in a pack, which a run deletes on proof.
    same_archive: SameArchive | None = None
    # The operator ticked "Delete in the run" for it, against the very
    # pack `same_archive` names (planning/delete_choices.py).
    delete_approved: bool = False
    # Which library the pack it makes goes into, and what the pre-check's
    # Library cell shows. A member of a pack set that merges has its set's,
    # since it is extracted into the library the set's pack is built in. None
    # only where no destination was resolved.
    library: LibraryPlace | None = None
    # It holds no model: what it holds, and what its library's option does
    # with it. None for a download holding a model, one whose contents are not
    # known, and every one that is not about to become a pack of its own.
    no_model: HoldsNoModel | None = None


def deleted_as_holding_no_model(up: IntakeUnitPlan) -> bool:
    """A planned download a run deletes without importing it: it holds no
    model, only pictures, documents, videos, programs and junk, and its
    library's option deletes packs like that. Never a member of a pack
    set or a cover for one - the pack it goes into has its models
    elsewhere - nor one adding to a pack. One definition, for the run
    that does it and the page that says it will; the run deletes it only
    once the extracted download agrees."""
    return (
        up.outcome is UnitOutcome.PLANNED
        and up.no_model is not None
        and up.no_model.goes
        and up.adds_to is None
        and not up.pack_set
        and not up.cover_for
    )


def deleted_as_already_held(up: IntakeUnitPlan) -> bool:
    """A download the pre-check found CONTAINED in a pack, with nothing
    else wrong with it: the one kind a run deletes without making anything
    of it, once every file is proven by SHA-256. Never on the
    archive-bytes match alone, which proves nothing file by file, and
    never a member of a pack set, whose set is held for as long as it is
    here. One definition, for the run that does it and the pages that say
    it will."""
    verdict = up.content_verdict
    return (
        up.needs_attention_reasons == [NeedsAttentionReason.ALREADY_IN_LIBRARY]
        and verdict is not None
        and verdict.verdict is ContentMatch.CONTAINED
        and not up.pack_set
    )


def deleted_on_approval(up: IntakeUnitPlan) -> bool:
    """A download a run deletes WITHOUT a proof, because the operator
    ticked "Delete in the run": the very archive a pack was made from,
    nothing else wrong with it, and the approval given against that same
    pack. Never a member of a pack set, for the reason
    deleted_as_already_held gives."""
    return (
        up.needs_attention_reasons == [NeedsAttentionReason.ALREADY_IN_LIBRARY]
        and up.same_archive is not None
        and up.delete_approved
        and not up.pack_set
    )


@dataclass
class ReportSummary:
    total_units: int
    planned_count: int
    needs_attention_count: int
    by_kind: dict[IntakeKind, int]
    by_needs_attention_reason: dict[NeedsAttentionReason, int]
    total_estimated_extracted_bytes: int
    # Units whose ONLY reason is ALREADY_IN_LIBRARY were already fully
    # processed by a previous run - not a real problem needing a human, so
    # they're counted separately here and excluded from
    # needs_attention_count, keeping "Attention required" meaningful once a
    # growing library means most units on a later pre-check are routine
    # repeats rather than something new.
    already_in_library_count: int = 0
    # The same argument as the line above, for a different routine
    # repeat. A unit whose sources have not finished downloading is not
    # a problem for a human to solve - the answer is always "run it
    # again later" - and there can be hundreds at once, since a
    # downloader may queue 200 files and work down them one at a time.
    # Counted separately and excluded from needs_attention_count so a
    # queue of downloads cannot bury the four things that ARE worth
    # looking at.
    still_downloading_count: int = 0
    # Real total size of every unit currently in stl_dl (any outcome) -
    # distinct from total_estimated_extracted_bytes, which only covers
    # PLANNED units' post-extraction estimate.
    total_dataset_size_bytes: int = 0
    # Planned units whose new files go into a pack already in the library
    # - counted in planned_count too.
    adding_count: int = 0
    # Planned units a run deletes without importing, as they hold no model
    # (deleted_as_holding_no_model) - counted in planned_count too.
    no_model_count: int = 0


#: Needs-attention reasons that will still be true next week. Everything
#: else a member can be held by resolves on its own (a download finishes)
#: or by an action somewhere else (a collision is renamed away); these do
#: not, so a note saying the set is "waiting for" one of them is telling
#: the operator to wait forever. What it actually needs is for the file
#: to leave the set.
NEVER_RESOLVES_ALONE = frozenset(
    {
        NeedsAttentionReason.UNRECOGNIZED_FORMAT,
        NeedsAttentionReason.PRECHECK_ERROR,
        NeedsAttentionReason.ARCHIVE_TOOL_MISSING,
    }
)


#: Needs-attention reasons a new name settles, and nothing else does: a
#: set held by one of them is not waiting for anything, it needs that
#: archive to be called something else, and its rows must not say that
#: the set is waiting.
SETTLED_BY_A_NAME = frozenset(
    {
        NeedsAttentionReason.DUPLICATE_NAME_IN_BATCH,
        NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT,
    }
)


@dataclass(frozen=True)
class PackSetBlocker:
    """One member holding its set up, and why.

    Carries the `unit_id` rather than only the name because the note is
    rendered under EVERY member's box, including this one's - and a
    blocker's own cell saying "waiting for <its own filename>" reads as
    a row waiting for itself. Matching on the display name would work
    today and break the first time two sources in one set share one.
    """

    unit_id: str
    display_name: str
    why: str
    #: True when `why` comes from NEVER_RESOLVES_ALONE, so every place
    #: that words this decides "fix it" against "wait for it" the same
    #: way.
    permanent: bool = False
    #: True when every reason is one a new name settles
    #: (SETTLED_BY_A_NAME): the words say the archive needs another name,
    #: not that the set is waiting for it.
    needs_a_name: bool = False


@dataclass
class PackSetPlan:
    """One pack the run will build out of several archives
    (planning/pack_sets.py), as this scan found it.

    `ready` is the whole decision: a set is processed whole or not at
    all, so anything that is not ready holds every one of its members
    back and `blocked_by` says, per member, why. `warning` is the other
    kind of problem - one that does not stop the run trying, but will
    make the merge refuse when it does (a destination that already
    exists), stated where it can still be corrected."""

    name: str
    member_unit_ids: list[str]
    ready: bool
    #: Every member holding the set up. Empty exactly when `ready` is
    #: True AND the set has enough archives - the two are separate
    #: questions, which is why `lone` is its own field.
    blocked_by: list[PackSetBlocker] = field(default_factory=list)
    destination: Path | None = None
    warning: str = ""
    #: Fewer than MIN_MEMBERS archives in the set, and no cover to
    #: explain why it is smaller. Recorded rather than inferred from an
    #: empty `blocked_by`: a set whose one archive is ALSO its blocker
    #: has both problems, and inferring it from the absence of the other
    #: meant the operator was told to wait for a file that was already
    #: there and never told the set was short.
    lone: bool = False
    #: The members that are the pack's COVER rather than one of its
    #: folders. They do not count towards the minimum - one archive plus
    #: its cover is an ordinary pack, not a merge - and their being
    #: unrecognized files is not what holds the set up.
    cover_unit_ids: list[str] = field(default_factory=list)
    #: The members that are model files downloaded without an archive
    #: (planning/pack_sets.at_the_root). They count towards the minimum
    #: like an archive, and in a set that merges their files go in the
    #: pack itself, beside the archives' folders, rather than in a folder
    #: of their own.
    root_unit_ids: list[str] = field(default_factory=list)
    #: How many members will actually become folders in the pack. Two or
    #: more is a merge; exactly one is that archive's own pack with a
    #: cover attached; none means the cover has nothing to join.
    archive_count: int = 0
    #: Where the pack is filed - chosen on the set's own row, since a set
    #: that merges is one pack and so has one category (planning/
    #: pack_sets.set_category). Only meaningful for a set that merges; a
    #: set of one archive and its cover is filed by that archive's box.
    category: str = UNSORTED_CATEGORY_NAME
    #: As IntakeUnitPlan.category_note, for the category chosen on the
    #: set's row.
    category_note: str = ""
    #: Every tag the pack will carry: the union of its archives' own, in
    #: member order. The set's Tags box writes through to each archive
    #: (planning/pack_tags.py), so this is a view, not a store.
    tags: list[str] = field(default_factory=list)
    #: The library the pack is built in, chosen on the set's row like its
    #: category; only meaningful for a set that merges.
    library: LibraryPlace | None = None
    #: The print technology the pack gets, on the set's row like its
    #: category: the set's own choice (planning/pack_sets.set_technology),
    #: else resin when any of its archives was found to be. "resin",
    #: "fdm" or None; only meaningful for a set that merges.
    technology: str | None = None
    #: What the set's archives were found to hold: "resin" when any one
    #: was, else None. Choosing it again takes the set's choice back.
    found_technology: str | None = None

    @property
    def merges(self) -> bool:
        """Two or more archives - the only case in which this set is a
        pack of its own, with a folder, a category and tags of its own.

        The 2 is planning/pack_sets.MIN_MEMBERS, written out because the
        planning package imports this module and not the other way round;
        test_pack_sets pins the two together."""
        return self.archive_count >= 2


@dataclass
class DryRunReport:
    generated_at: datetime
    source_root: Path
    unit_plans: list[IntakeUnitPlan]
    summary: ReportSummary
    marketing_strings_db_version: int = 0
    # Real total wall-clock time run_dry_run took, start to finish -
    # requested directly for the WebUI's Summary table ("Duration").
    elapsed_seconds: float = 0.0
    # The packs this batch will build out of several archives each, in
    # name order. Empty for a batch nobody has grouped, which is every
    # batch until somebody types in the Pack set column.
    pack_sets: list[PackSetPlan] = field(default_factory=list)
    #: The libraries as this pre-check found them (planning/
    #: library_choice.py). None for a report made before there was a
    #: choice to make.
    libraries: PrecheckLibraries | None = None
    #: Each download whose own name is not UTF-8 and that the download
    #: folder would not rename (planning/download_names.py), its name
    #: with each such byte as `\xNN`. No unit: listed under Attention
    #: required, to be renamed by hand.
    names_not_read: list[str] = field(default_factory=list)
    #: The downloads a run's scan left out because its Prepare had not
    #: listed them: each still in the download folder, for the next
    #: Prepare. Empty for Prepare's own.
    not_listed: list[str] = field(default_factory=list)
    #: How many edits on the Import page have moved a row between the
    #: report's sections since the scan. Each report drawn carries it,
    #: and an edit from a page drawn before the last move is answered
    #: with the whole report
    #: (webui/routes_admin_precheck._page_is_behind).
    rows_moved: int = 0


class RealUnitOutcome(Enum):
    EXTRACTED = "extracted"
    FAILED = "failed"
    SKIPPED = "skipped"  # was already NEEDS_ATTENTION at dry-run time; never attempted


@dataclass
class RealUnitResult:
    unit: IntakeUnit
    outcome: RealUnitOutcome
    destination: DestinationPlan | None = None
    # For SKIPPED: whatever dry-run flagged. For FAILED: exactly one of
    # [EXTRACTION_FAILURE], [EXTRACTION_TIMEOUT] or [VOLUMES_APART] -
    # split because the human action differs.
    needs_attention_reasons: list[NeedsAttentionReason] = field(default_factory=list)
    error_detail: str = ""
    operation_summary: list[str] = field(default_factory=list)
    # (relative_path, size_bytes, reason) for a unit that extracted
    # PARTIALLY. Non-empty means the archive listed files it could not
    # deliver; the unit is still EXTRACTED, because it is - a partial
    # extraction produces a real pack, and treating it as its own outcome
    # would drop it out of every count that already means "this worked".
    missing_files: list[tuple[str, int, str]] = field(default_factory=list)
    # Real (not estimated) numbers - source archive/folder size, actual
    # bytes on disk after extraction+compaction, and real wall-clock
    # processing time. 0 for SKIPPED/FAILED units that were never fully
    # processed (original_size_bytes is still populated for those - it's
    # just the source unit's known size, not something that needed
    # extraction to measure).
    original_size_bytes: int = 0
    extracted_size_bytes: int = 0
    elapsed_seconds: float = 0.0
    # What the run did that its outcome alone does not say: a download
    # deleted because every file of it was proven to be in a pack, one
    # kept because it could not be, or the files one added to a pack
    # already in the library.
    note: str = ""
    # The source was deleted because the library already holds every
    # file of it - proven by SHA-256, never on a CRC32.
    source_deleted: bool = False
    # The pack a download's new files were added to, by name. Empty for
    # every unit that became a pack of its own.
    added_to: str = ""
    # And its folder, where `destination` is the folder a pack of its own
    # would have had: what reads the files a run filed reads them there
    # (RunReport.filed_folders).
    added_to_path: Path | None = None
    # (what it was called, what it is called) for each file or folder
    # whose name was not UTF-8, read in a DOS code page on the way in.
    names_read: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class RunSummary:
    total_units: int
    extracted_count: int
    failed_count: int
    skipped_count: int
    # See ReportSummary.already_in_library_count - same split, same
    # reason, on the run-report side. skipped_count excludes these.
    already_in_library_count: int = 0
    # Units the run never reached because it was stopped. Split out of
    # skipped_count for the same reason as the field above: "skipped" on
    # this report means "needed attention at pre-check time", and a run
    # stopped at unit 10 of 5,000 would otherwise report 4,990 units as
    # needing a human.
    cancelled_count: int = 0
    # Downloads deleted without being imported, as they held no model
    # (NeedsAttentionReason.HOLDS_NO_MODEL) - not skipped either: the run
    # did what their library's option says.
    no_model_count: int = 0


@dataclass
class PackSetResult:
    """What became of one pack the operator said was several archives
    (planning/pack_sets.py), on the run side.

    `formed` False is not a failure of the set - it is the run reporting
    that the pack was not built and the packs it would have been built
    from are still standing separately, which is recoverable by hand and
    is why nothing here is undone. `detail` is what to do about it."""

    name: str
    formed: bool
    #: The packs that went in, or (when nothing was formed) the ones that
    #: landed anyway and are now separate packs in the library.
    pack_count: int
    destination: Path | None = None
    detail: str = ""


@dataclass
class RunReport:
    run_id: str
    generated_at: datetime
    source_root: Path
    #: The run's own folder in stl_tmp, which its packs are extracted
    #: into.
    stl_tmp_root: Path
    results: list[RealUnitResult]
    summary: RunSummary
    # One entry per pack set this run was asked to build, formed or not.
    # Empty for a run nobody grouped anything in.
    pack_sets: list[PackSetResult] = field(default_factory=list)
    #: The downloads its scan left where they are because their names are
    #: not UTF-8 and the download folder would not rename them
    #: (DryRunReport.names_not_read).
    names_not_read: list[str] = field(default_factory=list)
    #: The downloads it left in the download folder because its Prepare
    #: had not listed them (DryRunReport.not_listed): nothing of them
    #: touched.
    not_listed: list[str] = field(default_factory=list)

    def filed_folders(self) -> list[Path]:
        """The folders of the packs this run filed files into: each new
        pack's, each pack a download's new files were added to, and each
        pack set's, which holds the packs it was built from. A pack built
        into a set is listed at its own folder too, which is gone once the
        set is built; what walks these passes over a folder that is not
        there (execution/print_archive.print_files_in_packs). In the order
        filed, each once."""
        folders: list[Path] = []
        for result in self.results:
            if result.outcome is not RealUnitOutcome.EXTRACTED:
                continue
            if result.added_to_path is not None:
                folders.append(result.added_to_path)
            elif result.destination is not None and result.destination.stl_out_path is not None:
                folders.append(result.destination.stl_out_path)
        folders.extend(pack_set.destination for pack_set in self.pack_sets if pack_set.formed and pack_set.destination)
        return list(dict.fromkeys(folders))
