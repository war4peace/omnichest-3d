"""Pre-check orchestrator (*Prepare* on the pages; in the code "pre-check" and "dry
run"): scans stl_dl, resolves destinations, runs
already-in-library/collision/free-space checks, and produces a DryRunReport. Zero
filesystem *writes* anywhere in this call graph - it does real, deliberate reads
(hashing archive-backed units' full bytes via planning/library_match.py) rather than
being a purely cheap listing pass.

Opens a read-only library_db connection (only if the db file already
exists - never creates one, preserving "zero writes" even for a
from-scratch install with nothing yet to compare against) so every unit
can be checked against the whole library by content, unconditionally -
not just when its resolved destination happens to collide with something
(architecture.md, "Content signatures"). runner.py's run_batch calls this
internally at its own start - the same enrichment applies there too, now
that a run and its tidy-up are no longer required to stay DB-free (see library_db.py's
module docstring correction).

Of stl_tmp the pre-check asks only its free space, and makes nothing in it but a
scratch folder of its own for an archive inside an archive (planning/freespace.py,
scratch_folders). A run extracts each pack into a folder of the run's own there, so no
name at the top of stl_tmp is in any pack's way.

One exception to "zero writes": a download whose own name is not UTF-8 is renamed in
stl_dl to its reading in a DOS code page before the scan (planning/download_names.py).
No unit id, row or page can hold such a name; the one name the rename changes is one
nothing could show.

And the choice files forget what was typed for a download the scan no longer finds in
stl_dl (planning/spent_choices.forget_gone): every file is keyed by the download's
name, and an entry outliving its download was given to the next one of that name.
"""

from __future__ import annotations

import dataclasses
import logging
import sqlite3
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Callable
from typing import Protocol

from omnichest3d import library_db, library_folders, settings
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.discovery.models import IntakeKind, IntakeUnit
from omnichest3d.discovery.rar_volume_header import probe_rar_volume
from omnichest3d.discovery.scanner import scan_stl_dl
from omnichest3d.naming.marketing_strings import load_with_override
from omnichest3d.planning.collision import check_stl_out_collision
from omnichest3d.planning.completeness import check_unit_is_complete
from omnichest3d.planning.destination import resolve_destination
from omnichest3d.planning.duplicate_verification import verify_duplicate_pair
from omnichest3d.planning.library_match import (
    check_already_in_library,
    content_fingerprint,
    is_a_folder_download,
)
from omnichest3d.planning import (
    content_verdict,
    cover_choices,
    delete_choices,
    download_names,
    library_choice,
    modelless_downloads,
    name_overrides,
    overlap_choices,
    pack_sets,
    pack_tags,
    pack_technologies,
    prepared_list,
    spent_choices,
    volumes_apart,
)
from omnichest3d.planning.freespace import SequentialFreeSpaceGuard
from omnichest3d.planning.prepared_list import PreparedList
from omnichest3d.planning.unit_contents import held_paths
from omnichest3d.report.models import (
    NEVER_RESOLVES_ALONE,
    SETTLED_BY_A_NAME,
    ContentMatch,
    ContentVerdict,
    DestinationPlan,
    DryRunReport,
    IntakeUnitPlan,
    LibraryPlace,
    NeedsAttentionReason,
    PackSetBlocker,
    SameArchive,
    PackSetPlan,
    PrecheckLibraries,
    ReportSummary,
    UnitOutcome,
    deleted_as_holding_no_model,
)
from omnichest3d.report.render import format_size, reason_label
from omnichest3d.rendering.result import describe_exception

logger = logging.getLogger(__name__)

# Intake kinds that need a human before any extraction/planning is even
# attempted — these never reach destination/collision/space checks.
# DUPLICATE_PAIR is handled separately below (conditionally, via
# verify_duplicate_pair), not here.
_HARD_NEEDS_ATTENTION: dict[IntakeKind, NeedsAttentionReason] = {
    IntakeKind.ORPHAN: NeedsAttentionReason.UNRECOGNIZED_FORMAT,
}


def _is_lone_rar_volume(unit: IntakeUnit) -> bool:
    """A single-archive unit whose one .rar declares itself a volume.

    Extracting it would succeed - that is the danger. `unrar` reads a
    lone continuation volume without complaint and returns exit 0 for
    the entries it can see, so nothing downstream would ever raise; the
    run would simply build a pack out of a fraction of the archive and
    delete the source. The only place this can be caught is here, before
    any of it happens.
    """
    if unit.kind is not IntakeKind.SINGLE_ARCHIVE or len(unit.sources) != 1:
        return False
    source = unit.sources[0]
    if source.ext != "rar":
        return False
    info = probe_rar_volume(source.path)
    return info is not None and info.is_volume


class DryRunProgress(Protocol):
    """Optional live-progress callback (WebUI's Import page -
    architecture.md "Jobs" - the panel that shows the scan, discovered
    unit count, and a per-unit "Processing X... done in MM:SS.mmm" log
    so a long pre-check never looks stuck). Purely an observation hook -
    run_dry_run's return value and behavior are identical whether or
    not one is passed, and the CLI (omnichest3d.cli precheck) doesn't
    pass one at all."""

    def scan_started(self) -> None: ...
    def scan_finished(self, total_units: int) -> None: ...
    def unit_started(self, index: int, total: int, name: str) -> None: ...
    def unit_finished(self, index: int, total: int, name: str, elapsed_seconds: float) -> None: ...


#: How each share explains its own shortfall. Two sentences rather than
#: one shared template because the two numbers do not mean the same
#: thing: stl_tmp's is today's free space and is the same for every unit
#: in the batch, while stl_out's has already had every unit planned
#: ahead of this one subtracted from it (planning/freespace.py).
_SHORT_SHARE_NOTES = {
    "stl_tmp": lambda est: (
        f"The folder for unpacking has {format_size(est.headroom_bytes)} to spare."
    ),
    # The library the unit lands in, by name: with several, "stl_out" no longer
    # says which share to free.
    "stl_out": lambda est: (
        f"“{est.library_label}” has {format_size(est.stl_out_headroom_bytes)} to spare after the packs "
        "listed before this one."
    ),
}


def run_dry_run(
    config: Config,
    on_progress: DryRunProgress | None = None,
    *,
    cancel: threading.Event | None = None,
    listed: PreparedList | None = None,
) -> DryRunReport:
    """`cancel` stops the scan between units and reports on the ones it
    got to. Nothing here writes anything but the renames before the scan
    and what the choice files forget after it (the module's docstring), so
    a partial report is only ever a partial answer - and the run that
    matters redoes this scan from scratch anyway (execution/runner.py), so
    a short report can never become a short run.

    `listed`, for a run pressed on the Import page, is what its Prepare
    listed (planning/prepared_list.py): any other download the scan finds,
    one that arrived after Prepare or changed since, is left out before
    anything is planned, so it takes no name and joins no pack set, and is
    named in `not_listed`. The one thing it holds back is the pack set it
    is a member of. None plans every download, as `omnichest3d run` and
    Prepare itself do."""
    batch_start = time.monotonic()
    if on_progress is not None:
        on_progress.scan_started()
    marketing_db = load_with_override(config.config_path)
    # Names the operator typed into a previous pre-check's Renamed
    # column. Read here rather than inside resolve_destination so one
    # scan reads the file once, and so a run - which calls this - uses
    # exactly the names the pre-check it just showed did.
    hand_set_names = name_overrides.load(config.config_path)
    # Categories chosen in a previous pre-check (planning/pack_categories.py),
    # read once for the same reasons. A unit in a PACK SET that merges does
    # not use its own: several archives becoming one pack are filed as one,
    # by the category chosen on the set's row (pack_sets.categories), and
    # each is extracted into _UNSORTED until the merge moves it there. The
    # entry is kept rather than dropped, so an archive that leaves its set
    # goes back to where the operator said it should go. Read with the
    # libraries chosen beside them, once the libraries are known (below).
    set_names = pack_sets.load(config.config_path)
    set_members = set(set_names)
    # What the operator chose for each download that overlaps a pack
    # (planning/overlap_choices.py), read once.
    overlap_decisions = overlap_choices.load(config.config_path)
    # Downloads the operator said a run may delete although nothing in them
    # can be proven (planning/delete_choices.py).
    delete_approvals = delete_choices.load(config.config_path)
    sets_apart = volumes_apart.load(config.config_path)
    # Pictures the operator said belong with a download
    # (planning/cover_choices.py). A picture in a pack set stays there:
    # that box is on its row too, and was answered first.
    placed = {
        picture: target
        for picture, target in cover_choices.load(config.config_path).items()
        if picture not in set_names
    }
    # A download whose own name is not UTF-8, renamed to its reading
    # first, so the scan sees a name it can hold.
    readings = download_names.read(config.stl_dl_path, config.config_path)
    # A file placed by hand - in a pack set, or with a download - is never
    # taken by an inferred pairing (discovery/scanner.py).
    units = scan_stl_dl(
        config.stl_dl_path,
        marketing_db,
        hand_placed=frozenset(set_names) | frozenset(placed),
        placed=placed,
        volume_sets=set_names,
        names_read=readings.read,
    )
    # What was typed for a download no longer in stl_dl - deleted from the
    # share by hand, say - is forgotten before the next download of its
    # name is given it.
    for what, count in spent_choices.forget_gone(config.config_path, config.stl_dl_path, units):
        logger.info("forgot %d %s whose downloads are no longer in the download folder", count, what)
    # Only what Prepare listed, for a run: after the forgetting above,
    # which asks of every download in the folder, so nothing typed for
    # one left out here is forgotten.
    not_listed: list[str] = []
    waiting: dict[str, list[PackSetBlocker]] = {}
    if listed is not None:
        found = prepared_list.find(listed, units)
        units, not_listed, waiting = found.units, found.left, found.waiting
    # RAR volumes the scan joined into one archive leave the set that named
    # them one by one, unless it holds other downloads too
    # (pack_sets.as_scanned).
    set_names = pack_sets.as_scanned(set_names, units)
    set_members = set(set_names)
    merging = merging_set_members(units, set_names)

    sorted_units = sorted(units, key=lambda u: u.display_name.lower())
    total = len(sorted_units)
    if on_progress is not None:
        on_progress.scan_finished(total)

    conn = None
    if library_db.db_path(config.database_path).exists():
        conn = library_db.connect(config.database_path)
        library_db.initialize_schema(conn)
        # The Settings page's values, for this pre-check: the wait for an
        # unfinished download below is one of them.
        config = settings.apply(config, conn)

    # Which libraries a new pack can go to, and the categories each holds -
    # asked of each share once, for the whole batch.
    libraries = library_choice.found(conn, config)
    chosen = library_choice.chosen(config.config_path, libraries)
    chosen_categories = chosen.categories

    space_guard = SequentialFreeSpaceGuard(
        config.stl_tmp_path,
        config.free_space_floor_gb,
        config.free_space_safety_margin,
        conn,
        config.config_path,
    )

    unit_plans: list[IntakeUnitPlan] = []
    try:
        for index, unit in enumerate(sorted_units):
            if is_cancelled(cancel):
                break
            if on_progress is not None:
                on_progress.unit_started(index, total, unit.display_name)
            unit_start = time.monotonic()
            # One unit that raises is that unit's problem, not the batch's:
            # the runner has always isolated a failing unit, and this loop -
            # which the runner calls first - did not, so one archive a tool
            # answered strangely ended the pre-check, and a run with it, for
            # every archive in stl_dl.
            try:
                reasons: list[NeedsAttentionReason] = []
                notes: list[str] = []

                if (
                    unit.kind is IntakeKind.MULTIPART_ARCHIVE_GROUP
                    and unit.multipart is not None
                    and not unit.multipart.is_complete
                ):
                    # A spanned zip missing only its final `.zip` volume is
                    # the one incompleteness worth extracting anyway - see
                    # MultipartGroup.only_the_final_volume_is_missing for the
                    # measurement. It is planned, and comes out as a PARTIAL
                    # unit with the tail file recorded as missing, rather than
                    # being parked for a human who can do nothing about it.
                    if unit.multipart.only_the_final_volume_is_missing:
                        notes.append(
                            "The last volume, the .zip file, is missing. The run unpacks the other volumes "
                            "and marks the pack as partial."
                        )
                    else:
                        reasons.append(NeedsAttentionReason.INCOMPLETE_MULTIPART_GROUP)

                # A source that has not finished arriving must never be
                # extracted, copied or deleted, so this runs BEFORE the
                # orphan rule below and before anything resolves a
                # destination.
                #
                # Its position is load-bearing in both directions. Too late -
                # down at the `if not reasons:` gate that guards destination
                # resolution - and an ORPHAN is already carrying
                # UNRECOGNIZED_FORMAT, so the check never runs and a
                # browser's part-written `Foo.zip.crdownload` is called a
                # file the tool can't use. Too early - above the multipart
                # block - and a set that is simply missing volumes gets told
                # its ninth part "has no readable end", which is merely what
                # listing a lone volume looks like; "parts 1-8 never arrived"
                # is both truer and more useful, so that check keeps its
                # unit.
                #
                # INCOMPLETE_ARCHIVE now, upgraded to STILL_BEING_WRITTEN
                # after the loop for whichever of these is measurably
                # growing (see _probe_for_growth). The reason is not final
                # until then; the outcome is.
                if not reasons:
                    completeness = check_unit_is_complete(unit)
                    if completeness.incomplete:
                        # A missing archive program is its own reason: the
                        # file was never read, so calling it an incomplete
                        # download would send the operator after the wrong
                        # thing - and the clock below must not "upgrade"
                        # it to "still downloading" either. An encrypted
                        # archive is its own reason too, and for the same
                        # reason: nothing read it, so "incomplete
                        # download" is not what happened, and no amount of
                        # waiting changes it.
                        if completeness.tool_missing:
                            reasons.append(NeedsAttentionReason.ARCHIVE_TOOL_MISSING)
                        elif completeness.password_protected:
                            reasons.append(NeedsAttentionReason.PASSWORD_PROTECTED)
                        else:
                            reasons.append(NeedsAttentionReason.INCOMPLETE_ARCHIVE)
                        notes.append(completeness.detail)

                # `not reasons` so an in-progress download is not ALSO called
                # an unrecognized format: a half-written `Foo.zip.crdownload`
                # is an ORPHAN only because it has not finished being a zip
                # yet, and telling the operator it is an unrecognized file
                # invites them to delete it. It also keeps the unit's reason
                # list a pure "still arriving" one, which is what puts it in
                # the report's own section rather than in Attention required.
                if unit.kind in _HARD_NEEDS_ATTENTION and not reasons:
                    reasons.append(_HARD_NEEDS_ATTENTION[unit.kind])

                # A .rar that says it is one volume of a set, left standing
                # alone because no sibling volume could be identified for it
                # (discovery/scanner.py groups the ones that can be). Asked
                # last, and only of a unit with no other complaint: a
                # half-arrived volume is an INCOMPLETE_ARCHIVE first, and
                # telling the operator to go looking for a sibling that is
                # still downloading sends them after the wrong thing. Why
                # downloads the operator sees as separate were joined into
                # one set, when their names do not say so.
                if unit.multipart is not None and unit.multipart.joined_because:
                    notes.append(unit.multipart.joined_because)
                # A download whose name has no extension, classified by its
                # content, or a lone picture its name does not call one: the
                # row says why.
                for named in (
                    *unit.sources,
                    *(sidecar.file for sidecar in (*unit.cover_images, *unit.cover_videos)),
                ):
                    if named.named_by:
                        notes.append(f"The content of “{named.name}” says what the file is: {named.named_by}.")
                    # And one renamed because its name was not UTF-8:
                    # the row says what it was.
                    if named.read_from:
                        notes.append(
                            f"“{named.name}” was called “{named.read_from}”, a name in the old code page "
                            f"{named.code_page}."
                        )
                if not reasons and _is_lone_rar_volume(unit):
                    if unit.sources[0].apart:
                        # The files beside it that its name calls its
                        # set's are another's.
                        reasons.append(NeedsAttentionReason.VOLUMES_APART)
                        notes.append(unit.sources[0].apart)
                    else:
                        reasons.append(NeedsAttentionReason.UNGROUPED_RAR_VOLUME)
                # A set a run could not extract for the same reason, its
                # volumes the same since.
                if not reasons and (said := volumes_apart.why(sets_apart, unit)):
                    reasons.append(NeedsAttentionReason.VOLUMES_APART)
                    notes.append(said)

                if unit.kind is IntakeKind.DUPLICATE_PAIR:
                    safe_note, unsafe_note = verify_duplicate_pair(unit)
                    if safe_note:
                        notes.append(safe_note)
                    else:
                        reasons.append(NeedsAttentionReason.FOLDER_ARCHIVE_DUPLICATE)
                        if unsafe_note:
                            notes.append(unsafe_note)

                destination = None
                space_estimate = None
                source_hash = None
                already_matched_path = None
                unit_verdict = None
                adds_to = None
                same_archive = None
                place = None
                if not reasons:
                    # The library first, because the destination is a
                    # folder inside it (library_choice.py has the rule).
                    place = library_choice.place_of(
                        libraries,
                        chosen,
                        unit.unit_id,
                        merging_set=set_names.get(unit.unit_id) if unit.unit_id in merging else None,
                    )
                    destination, dest_notes = resolve_destination(
                        unit,
                        place.path,
                        marketing_db,
                        override=hand_set_names.get(unit.unit_id),
                        category=(
                            None
                            if unit.unit_id in merging
                            else chosen_categories.get(unit.unit_id)
                        ),
                    )
                    notes.extend(dest_notes)

                    verdict = None
                    if conn is not None:
                        match = check_already_in_library(unit, conn)
                        source_hash = match.source_hash
                        # By content first: what the download holds, file
                        # by file, against every pack. The archive-bytes
                        # match above is kept as the answer for a download
                        # whose contents cannot be listed, and as a fact
                        # worth stating when it has one - never trusted for
                        # a folder, whose cached hash an edit inside it
                        # does not move.
                        made_from = (
                            match.pack_id if match.matched and not is_a_folder_download(unit) else None
                        )
                        verdict = content_verdict.judge(
                            unit, destination, conn, also_index=(made_from,) if made_from else ()
                        )
                        unit_verdict = verdict
                        if verdict is not None:
                            notes.extend(content_verdict.describe(verdict, destination))
                        if verdict is not None and verdict.verdict is ContentMatch.CONTAINED:
                            reasons.append(NeedsAttentionReason.ALREADY_IN_LIBRARY)
                            already_matched_path = verdict.pack.stl_out_path
                        elif made_from is not None or (match.matched and verdict is None):
                            # The very archive a pack was made from, whose
                            # files are not all in that pack any more (the
                            # pack was edited after it was accepted), or
                            # whose files could not be listed at all. Still
                            # a repeat, so still skipped - but with nothing
                            # proven file by file, it is never deleted.
                            reasons.append(NeedsAttentionReason.ALREADY_IN_LIBRARY)
                            already_matched_path = match.pack_stl_out_path
                            same_archive = SameArchive(match.pack_id, match.pack_name, match.pack_stl_out_path)
                            # The run keeps it unless the operator approves
                            # its deletion - the box that does that is on
                            # the row, so the note says only what is known.
                            notes.append(
                                f"The pack “{match.pack_name}” in {Path(match.pack_stl_out_path).parent.name} "
                                "was made from this archive, but does not have every file of the archive now."
                            )
                        elif verdict is not None and verdict.verdict is ContentMatch.OVERLAP:
                            # Nothing happens to it until the operator says
                            # which it is, and then it is either more of
                            # that pack or a pack of its own.
                            in_a_set = unit.unit_id in set_members
                            decided = overlap_decision(
                                verdict, overlap_decisions.get(unit.unit_id), in_a_set=in_a_set
                            )
                            notes.extend(overlap_notes(verdict, decided, overlap_decisions.get(unit.unit_id), in_a_set))
                            # Adding needs the pack's own library to be
                            # writable. A choice made before it stopped
                            # being is asked again, and says why.
                            cannot_add = library_choice.add_refusal(
                                libraries, verdict.pack.name, verdict.pack.stl_out_path
                            )
                            if decided == overlap_choices.ADD and cannot_add:
                                decided = None
                                notes.append(cannot_add)
                            if decided == overlap_choices.ADD:
                                adds_to = verdict.pack
                            elif decided is None:
                                reasons.append(NeedsAttentionReason.OVERLAPS_A_PACK)
                                already_matched_path = verdict.pack.stl_out_path

                    # A download already in the library is not going to be
                    # extracted anywhere, so its would-be folder is in
                    # nobody's way.
                    if NeedsAttentionReason.ALREADY_IN_LIBRARY in reasons:
                        # Nor is its name of use to anyone.
                        notes = [note for note in notes if note not in dest_notes]
                    else:
                        # Its files go into a pack that exists, so no
                        # folder of its own is made and none can clash.
                        collision_out = (
                            check_stl_out_collision(destination.stl_out_path) if adds_to is None else None
                        )
                        if (
                            collision_out is not None
                            and collision_out.collides
                            and already_matched_path != str(destination.stl_out_path)
                        ):
                            # Suppressed only when the content check above
                            # already explains this exact destination - a
                            # clash with a pack that has none of it, or a
                            # match living elsewhere, still gets its own
                            # reason.
                            reasons.append(NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT)
                            # WHAT is on the name, said on the row rather
                            # than left for the operator to go and look
                            # (asked: "is the actual pack the same?").
                            # The verdict's own notes already said it
                            # when the pack there could be compared; this
                            # is for when it could not.
                            if not _verdict_describes(verdict, destination.stl_out_path):
                                notes.append(what_is_on_the_name(conn, destination.stl_out_path))

                    # Held, not filed elsewhere, when the library chosen for
                    # it cannot be written now (library_choice.py).
                    if (
                        place.refusal
                        and adds_to is None
                        and NeedsAttentionReason.ALREADY_IN_LIBRARY not in reasons
                    ):
                        reasons.append(NeedsAttentionReason.LIBRARY_NOT_WRITABLE)
                        notes.append(place.refusal)

                    # Only bother estimating space for a unit that's still
                    # actually a candidate for extraction - real profiling
                    # found this call (genuine archive extraction for exact
                    # sizing) was the dominant cost of a pre-check, paid even
                    # for units already known (from the checks just above) to
                    # be skipped for an unrelated reason, whose estimate would
                    # never be used at all.
                    if not reasons:
                        # Where its bytes land: the pack it adds to, or
                        # its own library.
                        lands_in = (libraries.containing(adds_to.stl_out_path) if adds_to else None) or place
                        space_estimate = space_guard.check(unit, lands_in)
                        if not space_estimate.sufficient:
                            reasons.append(NeedsAttentionReason.INSUFFICIENT_FREE_SPACE)
                            # Which share, in the note rather than in a
                            # second reason: both are one problem with one
                            # answer ("free some space"), and a badge that
                            # split them would be read no differently. What
                            # the operator cannot work out alone is which
                            # drive to go and free it on.
                            notes.append(
                                f"This download needs {format_size(space_estimate.estimated_extracted_bytes)}. "
                                + " ".join(
                                    _SHORT_SHARE_NOTES[share](space_estimate)
                                    for share in space_estimate.short_shares
                                )
                            )

                # A download about to become a pack of its own, holding no model:
                # its library's option for packs like that says what a run does
                # with it. Not a member of a pack set: its set's pack has its
                # models in another archive.
                no_model = None
                if (
                    not reasons
                    and conn is not None
                    and place is not None
                    and adds_to is None
                    and unit.unit_id not in set_members
                ):
                    no_model = modelless_downloads.judge(unit, conn, library_folders.folder(conn, place.id))
                    # One the run deletes is said by its own section; a
                    # note would outlive its being put in a pack set.
                    if no_model is not None and not no_model.goes:
                        notes.append(no_model.note)

                outcome = UnitOutcome.NEEDS_ATTENTION if reasons else UnitOutcome.PLANNED
                # What its files say about how it prints, for the Tech
                # cell: asked of every download with a destination, while
                # the database the content verdict cached its listing in is
                # still open - including one adding its files to a pack or
                # waiting for an overlap choice, which a choice on the page
                # can make a pack of its own without another pre-check.
                found_technology = (
                    found_technology_of(unit, destination, conn) if destination is not None else None
                )
                unit_plans.append(
                    IntakeUnitPlan(
                        unit=unit,
                        outcome=outcome,
                        found_technology=found_technology,
                        destination=destination,
                        space_estimate=space_estimate,
                        needs_attention_reasons=reasons,
                        notes=notes,
                        source_hash=source_hash,
                        content_verdict=unit_verdict,
                        adds_to=adds_to,
                        same_archive=same_archive,
                        delete_approved=(
                            same_archive is not None
                            and delete_approvals.get(unit.unit_id) == same_archive.pack_id
                        ),
                        library=place,
                        no_model=no_model,
                        category_note=chosen.category_notes.get(unit.unit_id, ""),
                    )
                )
            except Exception as e:  # noqa: BLE001 - the point is to catch whatever it was
                logger.exception("pre-check failed for %s", unit.display_name)
                unit_plans.append(
                    IntakeUnitPlan(
                        unit=unit,
                        outcome=UnitOutcome.NEEDS_ATTENTION,
                        needs_attention_reasons=[NeedsAttentionReason.PRECHECK_ERROR],
                        notes=[f"The error: {describe_exception(e)}"],
                    )
                )
            if on_progress is not None:
                on_progress.unit_finished(index, total, unit.display_name, time.monotonic() - unit_start)
        _prune_the_hash_cache_if_this_scan_can_say_so(conn, sorted_units, cancel)
    finally:
        if conn is not None:
            conn.close()

    _probe_for_growth(unit_plans, config.download_probe_seconds)
    # Before the duplicates are marked: two archives of one pack set that
    # the naming chain gives one name are two folders of one pack, not two
    # packs wanting one name.
    _number_set_members_apart(unit_plans, set_names, merging)
    _mark_duplicate_destinations(unit_plans)
    # LAST of the three batch passes, and that order is load-bearing: a
    # member held back by a growing download or by a name another unit in
    # this batch took has to already carry that reason before this pass
    # reads it, or the set would be called ready and the run would find
    # out the hard way.
    # The tags typed into a previous pre-check (planning/pack_tags.py),
    # read once and put on the plans. Unlike a pack set this is a fact
    # about one unit and nothing else - no membership to describe, no
    # hold to apply, nothing to recompute when one changes - which is
    # what makes the Tags column the cheapest editable cell on the page.
    chosen_tags = pack_tags.load(config.config_path)
    for up in unit_plans:
        up.tags = list(chosen_tags.get(up.unit.unit_id, ()))
    # And the print technology chosen for each (planning/pack_technologies.py),
    # over what its files were found to say.
    apply_technology_choices(unit_plans, pack_technologies.load(config.config_path))
    sets = prepared_list.hold(describe_pack_sets(unit_plans, set_names, libraries, chosen), waiting)
    hold_incomplete_pack_sets(unit_plans, sets)
    plan_pack_set_covers(unit_plans, sets)
    summary = summarize(unit_plans)
    return DryRunReport(
        generated_at=datetime.now(timezone.utc),
        source_root=config.stl_dl_path,
        unit_plans=unit_plans,
        summary=summary,
        marketing_strings_db_version=marketing_db.version,
        elapsed_seconds=time.monotonic() - batch_start,
        pack_sets=sets,
        libraries=libraries,
        names_not_read=readings.not_read,
        not_listed=not_listed,
    )


#: Said on a row whose operator chose "add" for a download in a pack
#: set: the set is what that download becomes part of.
IN_A_SET_CANNOT_ADD = (
    "This download is in a pack set, which makes a new pack. To add the new files to a pack instead, "
    "take the download out of the set."
)


def overlap_decision(
    verdict: ContentVerdict, choice: overlap_choices.OverlapChoice | None, *, in_a_set: bool
) -> str | None:
    """What an overlapping download is to become: overlap_choices.ADD,
    overlap_choices.IMPORT, or None while it waits for the operator.

    A choice counts only against the pack it was made against - one the
    verdict has since moved away from asks again - and "add" never for a
    download in a pack set, which becomes part of a new pack instead.
    Shared by the pre-check and the WebUI cell that records the choice,
    so the two cannot disagree about what a choice means."""
    if choice is None or verdict.pack is None or choice.pack_id != verdict.pack.pack_id:
        return None
    if choice.choice == overlap_choices.ADD and in_a_set:
        return None
    return choice.choice


def overlap_notes(
    verdict: ContentVerdict,
    decided: str | None,
    choice: overlap_choices.OverlapChoice | None,
    in_a_set: bool,
) -> list[str]:
    """What the row says about the choice. Empty while none is made."""
    pack = verdict.pack
    if decided == overlap_choices.ADD:
        adds = pack.only_in_download + pack.changed
        new = f"{adds:,} {'file' if adds == 1 else 'files'}"
        if pack.changed:
            new += (
                f", {f'{pack.changed:,} of them ' if adds > 1 else ''}under a name with (2), because the pack has "
                "another file of the same name"
            )
        return [f"You chose to add the new files to “{pack.name}”: {new}."]
    if decided == overlap_choices.IMPORT:
        return ["You chose to import this download as its own pack."]
    if choice is not None and choice.choice == overlap_choices.ADD and in_a_set and choice.pack_id == pack.pack_id:
        return [IN_A_SET_CANNOT_ADD]
    return []


def with_overlap_choice(plan: IntakeUnitPlan, choice: str) -> IntakeUnitPlan:
    """`plan` - one that overlaps a pack - as the pre-check would have made
    it with `choice` ("add", "import", or "" for none) recorded. For the
    WebUI cell that records a choice, so the page can move the row without
    a second scan; the run redoes the pre-check anyway and reaches the same
    state through run_dry_run.

    A newly planned unit has no space estimate: that is worked out by the
    next pre-check, which is the one a run makes."""
    verdict = plan.content_verdict
    chosen = overlap_choices.OverlapChoice(choice, verdict.pack.pack_id) if choice else None
    in_a_set = bool(plan.pack_set)
    decided = overlap_decision(verdict, chosen, in_a_set=in_a_set)
    said = {note for d in overlap_choices.CHOICES for note in overlap_notes(verdict, d, None, False)}
    said.add(IN_A_SET_CANNOT_ADD)
    notes = [note for note in plan.notes if note not in said] + overlap_notes(verdict, decided, chosen, in_a_set)
    reasons = [
        r
        for r in plan.needs_attention_reasons
        if r
        not in (
            NeedsAttentionReason.OVERLAPS_A_PACK,
            NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT,
            NeedsAttentionReason.LIBRARY_NOT_WRITABLE,
        )
    ]
    if plan.library is not None and plan.library.refusal:
        # Its own library matters only while it may become its own pack.
        notes = [note for note in notes if note != plan.library.refusal]
        if decided != overlap_choices.ADD:
            reasons.append(NeedsAttentionReason.LIBRARY_NOT_WRITABLE)
            notes.append(plan.library.refusal)
    destination = plan.destination.stl_out_path if plan.destination else None
    taken = destination is not None and destination.exists()
    if decided is None:
        reasons.append(NeedsAttentionReason.OVERLAPS_A_PACK)
        if taken and str(destination) != verdict.pack.stl_out_path:
            reasons.append(NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT)
    elif decided == overlap_choices.IMPORT and taken:
        reasons.append(NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT)
    return dataclasses.replace(
        plan,
        outcome=UnitOutcome.NEEDS_ATTENTION if reasons else UnitOutcome.PLANNED,
        needs_attention_reasons=reasons,
        notes=notes,
        adds_to=verdict.pack if decided == overlap_choices.ADD else None,
        space_estimate=plan.space_estimate if not reasons else None,
    )


def give_library(plan: IntakeUnitPlan, place: LibraryPlace) -> None:
    """Give `plan` its library, in place, after a pre-check cell changed it
    - its category, its library, its pack set - and hold it, or let it go,
    by whether that library can be written (LIBRARY_NOT_WRITABLE). The
    same rule run_dry_run applies as it plans each unit, for the WebUI to
    move a row without a second scan.

    The row moves only when that hold is all that changed: a row held for
    something else as well stays held, until the next pre-check says
    otherwise."""
    old = plan.library
    plan.library = place
    held_before = NeedsAttentionReason.LIBRARY_NOT_WRITABLE in plan.needs_attention_reasons
    reasons = [r for r in plan.needs_attention_reasons if r is not NeedsAttentionReason.LIBRARY_NOT_WRITABLE]
    notes = [note for note in plan.notes if old is None or not old.refusal or note != old.refusal]
    if place.refusal and plan.destination is not None and plan.adds_to is None:
        reasons.append(NeedsAttentionReason.LIBRARY_NOT_WRITABLE)
        notes.append(place.refusal)
    plan.needs_attention_reasons = reasons
    plan.notes = notes
    if (NeedsAttentionReason.LIBRARY_NOT_WRITABLE in reasons) != held_before:
        plan.outcome = UnitOutcome.NEEDS_ATTENTION if reasons else UnitOutcome.PLANNED


def _verdict_describes(verdict: ContentVerdict | None, stl_out_path) -> bool:
    """Whether the content verdict's notes already said what the pack at
    this destination holds of the download."""
    if verdict is None:
        return False
    compared = [verdict.pack, *verdict.named] if verdict.pack is not None else list(verdict.named)
    return any(pack.stl_out_path == str(stl_out_path) for pack in compared)


def what_is_on_the_name(conn, stl_out_path) -> str:
    """One sentence saying what is already sitting at this destination,
    for a unit whose name is taken, when the content verdict could not say
    it itself (it says it whenever it can).

    Three cases, and the difference between them is what the operator
    needs: no database at all (a from-scratch install, where nothing has
    been compared), a folder the library has never heard of (filed by
    hand, or adopted and since moved), and a pack whose files could not be
    compared with this download - its contents could not be listed.
    """
    if conn is None:
        return (
            f"A folder is already at {stl_out_path}. The files were not compared, because the library "
            "has no database yet."
        )
    row = library_db.find_pack_by_stl_out_path(conn, str(stl_out_path))
    if row is None:
        return (
            f"A folder is already at {stl_out_path}, and the library does not list the folder as a pack. "
            "Refresh the library to add the folder."
        )
    return (
        f"The files of this download could not be listed, so they were not compared with the pack "
        f"“{row['display_name']}”{content_verdict.added_on(row['accepted_at']).rstrip(',')}."
    )


def _prune_the_hash_cache_if_this_scan_can_say_so(
    conn: sqlite3.Connection | None,
    scanned: list[IntakeUnit],
    cancel: threading.Event | None,
) -> None:
    """Drop source_hash_cache and source_contents rows for units that are
    no longer in `stl_dl`, but only when this scan is entitled to say
    which those are.

    A pre-check is the only thing in the system that knows the complete
    live set, which is why the prune lives here - and all three of these
    conditions are ways for that knowledge to be wrong:

    - **No connection.** There is no database yet, so there is no cache.
    - **Cancelled.** A stopped scan has a partial unit list, and
      everything it did not reach would look like an archive that had
      gone.
    - **Nothing found.** A share that is unmounted, or a path pointed
      somewhere wrong, scans clean and looks exactly like an empty
      backlog. That case must be able to delete nothing at all - the
      cost of a wrong prune is real work (every remaining archive
      re-hashed, which is what the cache exists to avoid), so an empty
      scan is treated as no information rather than as "everything is
      gone".

    Best-effort: a cleanup that can fail a pre-check is a worse bargain
    than a few stale rows.
    """
    if conn is None or is_cancelled(cancel) or not scanned:
        return
    try:
        library_db.prune_source_hash_cache(conn, (unit.unit_id for unit in scanned))
        # What was read out of each download, on the same rule and for
        # the same reason.
        library_db.prune_source_contents(conn, (unit.unit_id for unit in scanned))
    except sqlite3.Error:
        logger.exception("could not prune the source hash cache")


def makes_a_folder(up: IntakeUnitPlan) -> bool:
    """A planned unit that becomes a folder of its own: not one whose files
    go into a pack already in the library."""
    return up.outcome is UnitOutcome.PLANNED and up.destination is not None and up.adds_to is None


def folder_key(destination: DestinationPlan) -> str:
    """What two units heading for one folder share: the stl_out
    destination, category and name (find_duplicate_destinations)."""
    return str(destination.stl_out_path or destination.stl_tmp_folder_name)


def renamed_destination(destination: DestinationPlan, name: str) -> DestinationPlan:
    """`destination` under another folder name, in the same category and
    library."""
    return dataclasses.replace(
        destination,
        stl_tmp_folder_name=name,
        stl_out_path=destination.stl_out_path.with_name(name) if destination.stl_out_path is not None else None,
    )


def _numbered(name: str, number: int) -> str:
    """`name (2)`, the name cut short first when the number would take it
    past a folder name's 255 bytes."""
    suffix = f" ({number})"
    budget = 255 - len(suffix.encode("utf-8"))
    return name.encode("utf-8")[:budget].decode("utf-8", "ignore").rstrip() + suffix


def numbered_apart_note(first: str, name: str, given: str) -> str:
    """What a pack set's archive numbered apart says, on its row."""
    return f"The folder inside the pack set is called “{given}”, because “{first}” is “{name}” too."


def number_set_members_apart(
    unit_plans: list[IntakeUnitPlan],
    set_of: Callable[[IntakeUnitPlan], str],
    *,
    exists: Callable[[DestinationPlan], bool] | None = None,
) -> dict[str, tuple[str, str]]:
    """unit_id -> (the folder name it gets, the unit_id of the archive that
    keeps the name), for every archive of a pack set heading for the folder
    another archive of the SAME set already has.

    Each archive of a set that merges becomes a folder of its own, and the
    merge moves those folders into the set's pack, so two of them that the
    naming chain gives one name - `husk+Red+AMS.3mf` and
    `husk+Red+AMS_stls.zip` are both `husk Red AMS` - are two folders of one
    pack, not two packs wanting one name. Marked a Duplicate name in batch,
    they would hold the whole set until one was renamed by hand. The later
    one is numbered, `husk Red AMS (2)`, as a file kept beside another of
    its name is; a name typed in the pre-check keeps it over one the chain
    made, and between two of a kind the first in scan order does. A member
    whose files go in the pack itself gives the name up to an archive before
    anything else is asked: its folder is gone once the set is built, so the
    archive's is the one left to carry the name - `husk+Red+AMS.3mf` at the
    root beside `husk Red AMS/`, not beside `husk Red AMS (2)/`.

    `set_of` is the set a unit's archive merges in, empty when none: the
    pre-check knows it from the sets file before it stamps the plans, the
    WebUI from the plans. `exists` asks the disk whether a numbered folder
    is free, which a pre-check does and a page render does not. Pure but
    for that."""
    makers = [up for up in unit_plans if makes_a_folder(up)]
    taken = {folder_key(up.destination) for up in makers}
    holders: dict[str, IntakeUnitPlan] = {}
    numbered: dict[str, tuple[str, str]] = {}
    for up in sorted(
        makers, key=lambda up: (bool(set_of(up)) and pack_sets.at_the_root(up.unit), not up.destination.hand_set)
    ):
        where = folder_key(up.destination)
        holder = holders.get(where)
        if holder is None:
            holders[where] = up
            continue
        name = set_of(up)
        if not name or set_of(holder) != name:
            # Two packs wanting one name: _mark_duplicate_destinations says so.
            continue
        number = 2
        while True:
            given = _numbered(up.destination.stl_tmp_folder_name, number)
            moved = renamed_destination(up.destination, given)
            if folder_key(moved) not in taken and not (exists is not None and exists(moved)):
                break
            number += 1
        taken.add(folder_key(moved))
        holders[folder_key(moved)] = up
        numbered[up.unit.unit_id] = (given, holder.unit.unit_id)
    return numbered


def _number_set_members_apart(
    unit_plans: list[IntakeUnitPlan], set_names: dict[str, str], merging: set[str]
) -> None:
    """number_set_members_apart, applied: each archive numbered gets its
    folder and a note saying why."""

    def taken_on_disk(destination: DestinationPlan) -> bool:
        return destination.stl_out_path is not None and destination.stl_out_path.exists()

    numbered = number_set_members_apart(
        unit_plans,
        lambda up: set_names.get(up.unit.unit_id, "") if up.unit.unit_id in merging else "",
        exists=taken_on_disk,
    )
    if not numbered:
        return
    names = {up.unit.unit_id: up.unit.display_name for up in unit_plans}
    for up in unit_plans:
        if up.unit.unit_id not in numbered:
            continue
        given, holder = numbered[up.unit.unit_id]
        name = up.destination.stl_tmp_folder_name
        up.destination = renamed_destination(up.destination, given)
        # Not of a member whose files go in the pack itself: no folder of its
        # own is left in the pack to be named so.
        if not pack_sets.at_the_root(up.unit):
            up.notes.append(numbered_apart_note(names[holder], name, given))


def find_duplicate_destinations(
    unit_plans: list[IntakeUnitPlan], *, set_of: Callable[[IntakeUnitPlan], str] | None = None
) -> dict[str, str]:
    """unit_id -> the display name of the unit that got the folder name
    first, for every planned unit heading somewhere already spoken for by
    another unit in the SAME batch.

    The one collision the filesystem check above cannot see: neither
    folder exists yet, so check_stl_out_collision passes, and the clash
    only surfaces mid-run
    - after the winner has been extracted, moved and had its source
    deleted, with the loser's own extraction work already spent on a unit
    that is about to be skipped.

    First in scan order keeps the name, because that is what the run does
    anyway: it processes units in this order, and the first one through
    creates the folder the second one then finds occupied. Saying so here
    only moves the answer earlier, onto the pre-check report where the
    person choosing the names can see it.

    Two ways to get here, and the second is not a typo the operator made:
    two hand-typed names that agree (planning/name_overrides.py), and two
    different vendor filenames that the naming chain normalizes to the
    same string.

    Pure - no filesystem access at all - so the WebUI can ask the same
    question of a report it is about to render (webui/routes_admin_jobs.py's
    _name_warnings) and get an answer that agrees with this one by
    construction.

    **Keyed on the stl_out destination - category AND name**, not on the
    bare folder name: two `Dragon`s bound for `Fantasy` and `Animals` do not
    share a destination. They do share `Dragon` in the run's folder in
    stl_tmp, but one at a time: the runner removes that folder after moving
    each unit out of it (execution/categorize.py), and creates it with
    `exist_ok=False`, so a leftover, or a pack left there for review, makes
    the second unit skipped with its source untouched rather than extracted
    into the first one's files.

    `set_of`, the set a unit's archive merges in, leaves out two archives
    of one set: the next pre-check numbers them apart
    (number_set_members_apart), so neither is skipped. The pre-check has
    done that already when it asks, and passes none.
    """
    taken: dict[str, IntakeUnitPlan] = {}
    losers: dict[str, str] = {}
    for up in unit_plans:
        # A download whose files go into a pack already in the library
        # makes no folder of its own, so it takes no name from anybody.
        if not makes_a_folder(up):
            continue
        where = folder_key(up.destination)
        holder = taken.get(where)
        if holder is None:
            taken[where] = up
        elif set_of is None or not set_of(up) or set_of(up) != set_of(holder):
            losers[up.unit.unit_id] = holder.unit.display_name
    return losers


def _probe_for_growth(unit_plans: list[IntakeUnitPlan], probe_seconds: float) -> None:
    """Upgrade INCOMPLETE_ARCHIVE to STILL_BEING_WRITTEN for the units
    something is actively writing to, in place, before anything counts
    them.

    **The clock decides the message, never the safety**. Both reasons
    keep every source and neither is ever processed, so being wrong here
    costs a word in a report - which is why a three-second probe is
    enough where no settle window would have been. A file Telegram has
    paused stays INCOMPLETE_ARCHIVE, and that is accurate about it: it is
    incomplete, and nothing is writing to it.

    After the loop and batched, like _mark_duplicate_destinations below,
    for a reason that matters at this installation's scale: the wait is
    paid ONCE for the whole batch rather than per unit, so 200 queued
    downloads cost the same three seconds as one. A batch with nothing
    suspect in it pays nothing at all and never sleeps.

    content_fingerprint is planning/library_match.py's, deliberately -
    it is already "the one place what counts as unchanged is decided",
    and a second definition of that here is how the source-hash cache
    and this check would eventually disagree about the same file.
    """
    suspects = [
        up
        for up in unit_plans
        if NeedsAttentionReason.INCOMPLETE_ARCHIVE in up.needs_attention_reasons
    ]
    if not suspects or probe_seconds <= 0:
        return

    def fingerprints() -> dict[str, str]:
        seen = {}
        for up in suspects:
            try:
                seen[up.unit.unit_id] = content_fingerprint(up.unit)
            except OSError:
                # Vanished mid-scan, which a download manager renaming
                # its finished file does. Left out of both readings, so
                # it simply stays INCOMPLETE_ARCHIVE.
                continue
        return seen

    before = fingerprints()
    time.sleep(probe_seconds)
    after = fingerprints()

    for up in suspects:
        unit_id = up.unit.unit_id
        if unit_id not in before or unit_id not in after or before[unit_id] == after[unit_id]:
            continue
        up.needs_attention_reasons = [
            NeedsAttentionReason.STILL_BEING_WRITTEN if r is NeedsAttentionReason.INCOMPLETE_ARCHIVE else r
            for r in up.needs_attention_reasons
        ]
        up.notes.append("The download grew while Prepare was running.")


def _mark_duplicate_destinations(unit_plans: list[IntakeUnitPlan]) -> None:
    """Turn every loser from find_duplicate_destinations into an ordinary
    needs-attention unit, in place, before the summary counts anything.

    After the per-unit loop rather than inside it, because it is the only
    check in this module that is about the batch rather than about one
    unit: a unit is only a duplicate relative to the destinations every
    OTHER unit resolved to, and half of them have not been resolved yet
    while the loop is running."""
    losers = find_duplicate_destinations(unit_plans)
    if not losers:
        return
    for up in unit_plans:
        first = losers.get(up.unit.unit_id)
        if first is None:
            continue
        up.outcome = UnitOutcome.NEEDS_ATTENTION
        up.needs_attention_reasons.append(NeedsAttentionReason.DUPLICATE_NAME_IN_BATCH)
        up.notes.append(duplicate_note(first, up.destination.stl_tmp_folder_name))


#: How every note duplicate_note writes ends, so the WebUI can take it off
#: a row whose name is free again.
DUPLICATE_NOTE_END = "so this download needs another name."


def duplicate_note(first: str, name: str) -> str:
    """What a download that wants a name another one in this pre-check
    has says, on its row."""
    return f"“{first}” makes a pack called “{name}” too, and comes first, {DUPLICATE_NOTE_END}"


def merging_set_members(units, sets: dict[str, str]) -> set[str]:
    """The unit_ids whose pack set merges: two or more of this scan's ARCHIVES
    carry its name. Their pack is the set's, filed by the category on the set's
    row, so their own category does not apply; every other member - an archive
    whose set is it and a cover - builds its own pack and is filed by its own
    Category box.

    Asked of the scanned units rather than of the file, for the reason
    describe_pack_sets gives: an archive that has left stl_dl is not a
    member any more."""
    archives: Counter[str] = Counter(
        sets[u.unit_id]
        for u in units
        if u.unit_id in sets and pack_sets.member_role(u) == pack_sets.MEMBER_ARCHIVE
    )
    return {u.unit_id for u in units if archives[sets.get(u.unit_id, "")] >= pack_sets.MIN_MEMBERS}


def found_technology_of(
    unit: IntakeUnit, destination: DestinationPlan, conn: sqlite3.Connection | None
) -> str | None:
    """"resin" when this download's own files say it prints in resin, else
    None: the same test a reading of a pack makes
    (library_db.detect_resin_signal_from_names), asked of the download.

    The names it reads are the pack's folder name, the download's own,
    and every folder and file inside it - the archive's listing, so a
    wrapper folder ("Presupported/") that a run's compaction would dissolve
    before the pack is walked still counts. What cannot be listed is
    judged by its names alone."""
    paths = held_paths(unit, conn) or []
    names = [unit.display_name, *(source.name for source in unit.sources)]
    exts = []
    for path in paths:
        parts = [part for part in path.replace("\\", "/").split("/") if part]
        names.extend(parts)
        if parts and "." in parts[-1]:
            exts.append(parts[-1].rsplit(".", 1)[1].lower())
    found = library_db.detect_resin_signal_from_names(destination.stl_tmp_folder_name, names, exts)
    return "resin" if found else None


def apply_technology_choices(unit_plans: list[IntakeUnitPlan], chosen: dict[str, str]) -> None:
    """Put the technology in force on every plan: the operator's choice
    where there is one (`chosen`, pack_technologies.load), else what its
    files were found to say. What the Tech cell shows is what the pack
    gets."""
    for up in unit_plans:
        choice = chosen.get(up.unit.unit_id)
        up.technology = pack_technologies.as_column(choice) if choice else up.found_technology


def describe_pack_sets(
    unit_plans: list[IntakeUnitPlan],
    sets: dict[str, str],
    libraries: PrecheckLibraries,
    chosen: library_choice.Chosen,
) -> list[PackSetPlan]:
    """Which packs this batch would build out of several archives each
    (planning/pack_sets.py), and whether each one can be.

    `chosen` holds each set's category and library, chosen on the set's
    row (pack_sets.categories, pack_sets.libraries); a set without a
    category is filed in `_UNSORTED`, and one without a library goes where
    the rule sends it (library_choice.py). The members are extracted into
    that library's `_UNSORTED` as they always were, and the merge that
    builds the set moves them into its folder.

    Stamps every unit with the set it is in and changes nothing else, so
    the WebUI can ask the same question again after an edit without a
    second scan - and get an answer that agrees with this one by
    construction. Acting on it is hold_incomplete_pack_sets below.

    A member whose ONLY problem is PACK_SET_INCOMPLETE does not count as
    blocking, and that is not a special case - it is the difference
    between a fact and its own consequence. That reason was put there by
    a previous hold of this very set; reading it back as evidence would
    make a set that has just been completed stay held until somebody ran
    another pre-check, blaming the hold on the hold.

    A unit whose set names an archive that is no longer in stl_dl is NOT
    held by its absence: the members are the units this scan found, so a
    deleted or already-processed sibling simply stops being one. Nothing
    can be held forever by a file that is gone.
    """
    for up in unit_plans:
        up.pack_set = sets.get(up.unit.unit_id, "")
        up.cover_for = ""
        up.set_merges = False
    if not sets:
        return []
    by_name: dict[str, list[IntakeUnitPlan]] = {}
    for up in unit_plans:
        if up.pack_set:
            by_name.setdefault(up.pack_set, []).append(up)

    described: list[PackSetPlan] = []
    for name in sorted(by_name, key=str.lower):
        members = by_name[name]
        covers = [up for up in members if pack_sets.member_role(up.unit) == pack_sets.MEMBER_COVER]
        archives = [up for up in members if up not in covers]
        blocked = [
            _blocker(up, problems)
            for up, problems in ((up, _blocking_problems(up)) for up in members)
            if problems
        ]
        # A cover does not count towards the minimum, so one archive and
        # its cover is READY and is not a merge - the archive's own pack,
        # named by its Renamed box, with the picture attached. A cover
        # with NO archive is held instead: there is nothing for it to
        # join, which `archive_count` says and the note reads off.
        lone = not covers and len(archives) < pack_sets.MIN_MEMBERS
        merges = len(archives) >= pack_sets.MIN_MEMBERS
        category = chosen.set_categories.get(name, UNSORTED_CATEGORY_NAME) if merges else UNSORTED_CATEGORY_NAME
        place = library_choice.place_of_set(libraries, chosen, name)
        destination = place.path / category / name
        if archives:
            for up in covers:
                up.cover_for = name
        for up in members:
            up.set_merges = merges
        # The pack's tags, as its row shows them: the union of its
        # archives' own, which is also what the merge leaves on the pack
        # (library_db.merge_packs carries every member's tags across).
        tags: list[str] = []
        for up in archives:
            for tag in up.tags:
                if tag.casefold() not in {t.casefold() for t in tags}:
                    tags.append(tag)
        # The pack's technology, on the set's row: resin when any
        # archive's files say so, unless the set's own choice says
        # otherwise. The run gives every archive the set's, so the merge's
        # fold leaves exactly this on the pack.
        found = "resin" if any(up.found_technology == "resin" for up in archives) else None
        set_choice = chosen.set_technologies.get(name) if merges else None
        technology = pack_technologies.as_column(set_choice) if set_choice else found
        described.append(
            PackSetPlan(
                name=name,
                member_unit_ids=[up.unit.unit_id for up in members],
                ready=not blocked and not lone and bool(archives),
                blocked_by=blocked,
                destination=destination,
                warning=_pack_set_warning(name, destination, unit_plans, merges=merges),
                lone=lone,
                cover_unit_ids=[up.unit.unit_id for up in covers],
                root_unit_ids=[up.unit.unit_id for up in archives if pack_sets.at_the_root(up.unit)],
                archive_count=len(archives),
                category=category,
                category_note=chosen.set_category_notes.get(name, "") if merges else "",
                tags=tags,
                library=place if merges else None,
                technology=technology if merges else None,
                found_technology=found if merges else None,
            )
        )
    return described


def _blocking_problems(up: IntakeUnitPlan) -> list[NeedsAttentionReason]:
    """The reasons this member holds its set up, which for a cover is
    not all of them.

    A cover is an ORPHAN by classification - that is the whole reason
    the operator had to place it by hand - so reading UNRECOGNIZED_FORMAT
    back as evidence would hold the set for the fact that made it
    necessary. Exactly the shape already argued for PACK_SET_INCOMPLETE
    above: a consequence is not evidence.

    Every OTHER reason still blocks, and that matters - a cover still
    being written is a real wait, and copying it half-arrived would put
    a truncated JPEG in the pack and delete the good one.
    """
    problems = _real_problems(up)
    if pack_sets.member_role(up.unit) == pack_sets.MEMBER_COVER:
        problems = [r for r in problems if r is not NeedsAttentionReason.UNRECOGNIZED_FORMAT]
    return problems


def _blocker(up: IntakeUnitPlan, problems: list[NeedsAttentionReason]) -> PackSetBlocker:
    """One member's entry in its set's `blocked_by`.

    `permanent` is decided here, from the reasons, so the cell, the sets
    section, the pipeline panel and the run report cannot disagree about
    whether a set is waiting for something or stuck on it. ALL of them:
    one reason that resolves on its own is enough to make waiting the
    honest word, since the set has to wait for it regardless.
    """
    return PackSetBlocker(
        unit_id=up.unit.unit_id,
        display_name=up.unit.display_name,
        why=", ".join(reason_label(r.value) for r in problems),
        permanent=all(r in NEVER_RESOLVES_ALONE for r in problems),
        needs_a_name=all(r in SETTLED_BY_A_NAME for r in problems),
    )


def _real_problems(up: IntakeUnitPlan) -> list[NeedsAttentionReason]:
    """This unit's reasons, minus the one a pack set put there itself."""
    return [r for r in up.needs_attention_reasons if r is not NeedsAttentionReason.PACK_SET_INCOMPLETE]


def hold_incomplete_pack_sets(unit_plans: list[IntakeUnitPlan], described: list[PackSetPlan]) -> None:
    """Turn every member of a set that is not ready into an ordinary
    needs-attention unit, in place, before the summary counts anything.

    **A set is processed whole or not at all**, which is the decision
    this enforces. The alternative - process whatever is ready now and
    let the latecomer arrive as its own pack - looks kinder and is not: a
    merged pack cannot absorb a pack afterwards without nesting it a
    level deeper, so the archive that missed the run is a manual cleanup
    forever, which is the exact situation this whole feature exists to
    remove. Holding costs one run.

    Nothing is touched by a hold. A held member is an ordinary
    needs-attention unit whose source is still sitting in stl_dl, and the
    next run picks the whole set up once its last member is ready.

    **A set of ONE is held too.** It is not a smaller version of the
    operation (execution/merge.py refuses under two packs for the same
    reason), and the likeliest way to end up with one is a typo in the
    fifth box - which would otherwise split a set into four plus one
    silently, and quietly produce exactly the wrong-pack outcome the
    operator was avoiding.

    **No note.** Why the set is held is said from the set's own plan, in
    the member's Description (report/render.pack_set_hold_sentences), so
    it is never a stale copy: a note written here said "held for the pack
    set ... - a pack set needs at least two archives" under a set that
    had since been given its second.
    """
    held = {plan.name for plan in described if not plan.ready}
    if not held:
        return
    for up in unit_plans:
        if up.pack_set not in held or up.outcome is not UnitOutcome.PLANNED:
            continue
        up.outcome = UnitOutcome.NEEDS_ATTENTION
        up.needs_attention_reasons.append(NeedsAttentionReason.PACK_SET_INCOMPLETE)


#: How plan_pack_set_covers' note on a cover begins, so
#: replan_pack_sets can find a cover it planned and take that back.
_COVER_NOTE_START = "The cover for the pack “"


def replan_pack_sets(unit_plans: list[IntakeUnitPlan], described: list[PackSetPlan]) -> None:
    """The holds and the covers again, both ways, in place, after the
    page changed which download is in which set.

    A typed set name redescribes the sets and moves the holds with them.
    With every hold as the scan had put it, a second download typed into
    a set of one would leave the first under Attention required, while
    the Pack sets section said the set was ready, and Run built it. The
    page shows what Run would do: a set that becomes ready takes its
    downloads out of Attention required, and one that stops being ready
    puts them in.

    What a hold or a cover's plan changed is taken back first, from what
    each left on the unit, and then both are applied afresh. A hold only
    ever moves a PLANNED unit and adds PACK_SET_INCOMPLETE, so a unit
    with no other reason was planned before it. A cover is planned only
    out of UNRECOGNIZED_FORMAT, which its note says it replaced.
    """
    for up in unit_plans:
        if NeedsAttentionReason.PACK_SET_INCOMPLETE in up.needs_attention_reasons:
            up.needs_attention_reasons = _real_problems(up)
            if not up.needs_attention_reasons:
                up.outcome = UnitOutcome.PLANNED
        if any(note.startswith(_COVER_NOTE_START) for note in up.notes):
            up.notes = [note for note in up.notes if not note.startswith(_COVER_NOTE_START)]
            if NeedsAttentionReason.UNRECOGNIZED_FORMAT not in up.needs_attention_reasons:
                up.needs_attention_reasons.append(NeedsAttentionReason.UNRECOGNIZED_FORMAT)
            up.outcome = UnitOutcome.NEEDS_ATTENTION
    hold_incomplete_pack_sets(unit_plans, described)
    plan_pack_set_covers(unit_plans, described)


def plan_pack_set_covers(unit_plans: list[IntakeUnitPlan], described: list[PackSetPlan]) -> None:
    """Turn a ready set's cover from an unrecognized file into work.

    The run has something to do with it - copy it into the pack it was
    named for - so leaving it in Attention required would be telling the
    operator to deal with a file the run is about to deal with. The
    reason goes with the outcome: UNRECOGNIZED_FORMAT was true of the
    file on its own and stopped being true the moment it was given a
    pack.

    It stays without a `destination`, which is not an oversight. A
    destination is a pack this unit becomes; this one becomes a file
    inside somebody else's, and only after that pack exists - so
    execution/runner.py holds it back and attaches it as the set is
    formed. `cover_for` is what says so.

    Only for READY sets: a cover whose set is held is held with it, and
    that is what keeps it sitting in stl_dl instead of being swept.
    """
    ready = {plan.name for plan in described if plan.ready}
    for up in unit_plans:
        if not up.cover_for or up.cover_for not in ready:
            continue
        up.outcome = UnitOutcome.PLANNED
        up.needs_attention_reasons = [
            r for r in up.needs_attention_reasons if r is not NeedsAttentionReason.UNRECOGNIZED_FORMAT
        ]
        up.notes.append(f"{_COVER_NOTE_START}{up.cover_for}”.")


def _pack_set_warning(
    name: str, destination: Path, unit_plans: list[IntakeUnitPlan], *, merges: bool
) -> str:
    """What is already spoken for about the folder this set is heading
    for, in the words shown under it. Empty when nothing is.

    A warning rather than a hold, for the same reason a name that is
    already taken is stored and warned about rather than refused
    (webui/routes_admin_precheck._name_warnings): the operator can see it and act,
    and the run says the same thing again if they do not - execution/
    merge.apply_merge refuses a destination that exists, which leaves the
    members as separate packs and nothing lost.

    The batch half is the one that is easy to miss: a unit landing at
    the set's own destination first - a member called exactly what the
    set is called, while the set is filed in `_UNSORTED` where members
    are extracted to - means the merge that would have gathered it up
    cannot be made.

    BOTH halves are about a folder named after the SET, so both apply only when
    the set is actually going to make one. A set of one archive and its cover does
    not: nothing is merged, the pack is the one that archive makes on its own, and
    the set name is only the label joining the picture to it. Warning there told
    the operator to rename the very thing they had just named - reported, on an
    archive whose typed name and set name were deliberately the same.
    """
    if not merges:
        return ""
    if destination.exists():
        return (
            f"{destination.parent.name} already has a pack called “{destination.name}”. "
            "Give the pack set another name."
        )
    for up in unit_plans:
        # _real_problems rather than the outcome, for the same reason
        # describe_pack_sets uses it: a member held by THIS set is still
        # a unit heading for that folder name, and it is the likeliest
        # one to be wearing the set's own name.
        if _real_problems(up) or up.destination is None:
            continue
        # The whole path, category and all: a set filed in Marvel is not
        # in the way of an archive with the set's name that is filed in
        # _UNSORTED - which is where every member is extracted to first.
        if up.destination.stl_out_path == destination:
            return (
                f"The download “{up.unit.display_name}” also makes a pack called “{name}” in "
                f"{destination.parent.name}. Give the download or the pack set another name."
            )
    return ""


def summarize(unit_plans: list[IntakeUnitPlan]) -> ReportSummary:
    """The counts at the top of a report. Public because the WebUI
    recounts after an edit that moves a unit from one table to another
    (an overlap choice)."""
    by_kind = Counter(up.unit.kind for up in unit_plans)
    reason_counter: Counter[NeedsAttentionReason] = Counter()
    for up in unit_plans:
        reason_counter.update(up.needs_attention_reasons)
    planned = [up for up in unit_plans if up.outcome is UnitOutcome.PLANNED]
    total_extracted = sum(up.space_estimate.estimated_extracted_bytes for up in planned if up.space_estimate)
    # A unit whose ONLY reason is ALREADY_IN_LIBRARY was already fully
    # processed by a previous run - counted separately, not as a genuine
    # "needs attention" item (see ReportSummary). A unit with
    # ALREADY_IN_LIBRARY plus a real problem (e.g. a genuine collision)
    # stays counted as needs-attention.
    already_in_library = [
        up for up in unit_plans if up.needs_attention_reasons == [NeedsAttentionReason.ALREADY_IN_LIBRARY]
    ]
    # Real total size of everything currently sitting in stl_dl, regardless
    # of outcome - distinct from total_estimated_extracted_bytes (PLANNED
    # units only, post-extraction estimate) - "how big is the whole
    # dataset right now" rather than "how much would a run add."
    total_dataset_size = sum(up.unit.total_size_bytes for up in unit_plans)
    # The same split as already_in_library above, for the other routine
    # repeat. A unit whose sources are still arriving is not a problem
    # for a human to solve - the answer is always "later" - and there
    # can be hundreds at once here.
    still_downloading = [
        up
        for up in unit_plans
        if up.needs_attention_reasons
        and all(
            reason
            in (
                NeedsAttentionReason.STILL_BEING_WRITTEN,
                NeedsAttentionReason.INCOMPLETE_ARCHIVE,
            )
            for reason in up.needs_attention_reasons
        )
    ]
    return ReportSummary(
        total_units=len(unit_plans),
        planned_count=len(planned),
        needs_attention_count=(
            len(unit_plans) - len(planned) - len(already_in_library) - len(still_downloading)
        ),
        by_kind=dict(by_kind),
        by_needs_attention_reason=dict(reason_counter),
        total_estimated_extracted_bytes=total_extracted,
        already_in_library_count=len(already_in_library),
        still_downloading_count=len(still_downloading),
        total_dataset_size_bytes=total_dataset_size,
        adding_count=sum(1 for up in planned if up.adds_to is not None),
        no_model_count=sum(1 for up in planned if deleted_as_holding_no_model(up)),
    )
