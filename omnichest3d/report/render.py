"""Text, JSON, and HTML rendering of a DryRunReport and a RunReport.

Units matched ALREADY_IN_LIBRARY (and nothing else) are rendered in their
own quiet "Already in library" section/count, separate from "Attention
required"/"Skipped units" - see _is_already_in_library_only and
report/models.py's already_in_library_count. ALREADY_IN_LIBRARY matches
real, routine, already-handled units on every pre-check/run, which among the
genuine problems (collisions, insufficient space) would bury new items under
a growing pile of non-problems.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
import hashlib
import html as html_lib
import json
from dataclasses import asdict, dataclass
from urllib.parse import quote

from omnichest3d import pace
from omnichest3d.constants import (
    COVER_IMAGE_EXTS,
    MODEL_EXTS,
    ORPHAN_DEFAULT_BUCKET,
    ORPHAN_TYPE_BUCKETS,
    UNSORTED_CATEGORY_NAME,
    VIDEO_SIDECAR_EXTS,
)
from omnichest3d.discovery.models import IntakeKind, unit_id_of
from omnichest3d.discovery.scanner import sidecar_kind
from omnichest3d.planning import content_verdict, pack_technologies
from omnichest3d.report.models import (
    ContentMatch,
    DryRunReport,
    NeedsAttentionReason,
    PackSetPlan,
    PrecheckLibraries,
    RealUnitOutcome,
    RealUnitResult,
    RunReport,
    SETTLED_BY_A_NAME,
    UnitOutcome,
    deleted_as_already_held,
    deleted_as_holding_no_model,
    deleted_on_approval,
)
from omnichest3d.webui.polling import polled

#: Every renderer below escapes user data with this - real filenames
#: in stl_dl contain "&", accents, emoji and quotes. Module-level so
#: the small helpers that build one cell can reach it too.
esc = html_lib.escape


def render_text(report: DryRunReport) -> str:
    lines: list[str] = []
    lines.append(f"=== Pre-check: {report.source_root} ===")
    lines.append(f"Generated: {report.generated_at.isoformat()}")
    lines.append(f"Duration: {format_elapsed(report.elapsed_seconds)}")
    lines.append("")
    s = report.summary
    lines.append(f"Total intake units: {s.total_units}")
    lines.append(f"  Planned:              {s.planned_count}")
    if s.no_model_count:
        lines.append(f"    holding no model:   {s.no_model_count} (deleted by a run)")
    lines.append(f"  Already in library:   {s.already_in_library_count}")
    lines.append(f"  Still downloading:    {s.still_downloading_count}")
    lines.append(f"  Needs attention:      {s.needs_attention_count + len(report.names_not_read)}")
    lines.append(f"Dataset size: {format_size(s.total_dataset_size_bytes)}")
    lines.append(f"Estimated total extracted size: {s.total_estimated_extracted_bytes / 1e9:.2f} GB")
    lines.append("")
    lines.append("--- By kind ---")
    for kind, count in sorted(s.by_kind.items(), key=lambda kv: kv[0].value):
        lines.append(f"  {kind.value}: {count}")
    lines.append("")
    if s.by_needs_attention_reason:
        lines.append("--- Needs-attention reasons ---")
        for reason, count in sorted(s.by_needs_attention_reason.items(), key=lambda kv: kv[0].value):
            lines.append(f"  {reason.value}: {count}")
        lines.append("")

    lines.append("--- Needs-attention units ---")
    for up in report.unit_plans:
        if up.outcome is not UnitOutcome.NEEDS_ATTENTION or _is_already_in_library_only(up.needs_attention_reasons):
            continue
        if _is_still_downloading_only(up.needs_attention_reasons):
            continue
        reasons = ", ".join(r.value for r in up.needs_attention_reasons)
        notes = f" ({' '.join(up.notes)})" if up.notes else ""
        lines.append(f"  [{up.unit.kind.value}] {up.unit.display_name} -> {reasons}{notes}")
    for name in report.names_not_read:
        lines.append(f"  {name} -> name not UTF-8 ({NAME_NOT_READ})")

    lines.append("")

    already_in_library = [
        up
        for up in report.unit_plans
        if up.outcome is UnitOutcome.NEEDS_ATTENTION and _is_already_in_library_only(up.needs_attention_reasons)
    ]
    if already_in_library:
        lines.append("--- Already in library ---")
        for up in already_in_library:
            notes = f" ({' '.join(up.notes)})" if up.notes else ""
            fate = (
                "deleted by a run once proven"
                if deleted_as_already_held(up)
                else "deleted by a run, as you approved"
                if deleted_on_approval(up)
                else "skipped"
            )
            lines.append(f"  [{up.unit.kind.value}] {up.unit.display_name} - {fate}{notes}")
        lines.append("")

    no_model = [up for up in report.unit_plans if deleted_as_holding_no_model(up)]
    if no_model:
        lines.append("--- Holding no model (deleted by a run, not imported) ---")
        for up in no_model:
            lines.append(f"  [{up.unit.kind.value}] {up.unit.display_name} - {up.no_model.holds}")
        lines.append("")

    still_downloading = [
        up
        for up in report.unit_plans
        if up.outcome is UnitOutcome.NEEDS_ATTENTION and _is_still_downloading_only(up.needs_attention_reasons)
    ]
    if still_downloading:
        lines.append("--- Still downloading or incomplete (skipped, nothing touched) ---")
        for up in still_downloading:
            notes = f" ({' '.join(up.notes)})" if up.notes else ""
            lines.append(f"  [{up.unit.kind.value}] {up.unit.display_name}{notes}")
        lines.append("")
    if report.pack_sets:
        lines.append("--- Pack sets ---")
        for plan in report.pack_sets:
            state = "ready" if plan.ready else "HELD"
            filed = f", filed in {plan.category}" if plan.merges else ""
            lines.append(f"  {plan.name} ({len(plan.member_unit_ids)} archives): {state}{filed}")
            if plan.merges and plan.tags:
                lines.append(f"      tags: {', '.join(plan.tags)}")
            if not plan.ready:
                lines.append(f"      {pack_set_state(plan)}")
            if plan.warning:
                lines.append(f"      {plan.warning}")
        lines.append("")
    adding = [up for up in report.unit_plans if up.outcome is UnitOutcome.PLANNED and up.adds_to is not None]
    if adding:
        lines.append("--- Adding to packs already in the library ---")
        for up in adding:
            notes = f" ({' '.join(up.notes)})" if up.notes else ""
            lines.append(f"  [{up.unit.kind.value}] {up.unit.display_name} -> {up.adds_to.stl_out_path}{notes}")
        lines.append("")
    lines.append("--- Planned units ---")
    for up in report.unit_plans:
        if up.outcome is not UnitOutcome.PLANNED or up.adds_to is not None:
            continue
        dest = up.destination.stl_tmp_folder_name if up.destination else "?"
        category = f" (-> {up.destination.stl_out_path})" if up.destination and up.destination.stl_out_path else ""
        notes = f" ({' '.join(up.notes)})" if up.notes else ""
        lines.append(f"  [{up.unit.kind.value}] {up.unit.display_name} -> {dest}{category}{notes}")

    return "\n".join(lines)


def _humanize(enum_value: str) -> str:
    return enum_value.replace("_", " ").capitalize()


# Overrides where the mechanical "replace underscores, capitalize" transform
# doesn't read clearly to an end user - "loose_file_group" in particular was
# real user-reported confusion (it sounds like it might mean unrecognized/
# orphan files; it actually means recognized model file(s) sitting loose in
# stl_dl with no archive wrapper - a real, different, and already-labeled-
# separately "orphan" kind is the one for unrecognized junk).
_KIND_LABELS = {
    "multipart_archive_group": "Multipart archives",
    "loose_file_group": "Loose file(s)",
    "orphan": "Unrecognized item",
}


def _kind_label(kind_value: str) -> str:
    return _KIND_LABELS.get(kind_value, _humanize(kind_value))


# Same idea as _KIND_LABELS, for NeedsAttentionReason: the issue as the
# page names it, on a row's badge and in the Summary's counts under its
# Attention required line (attention_issues)
# - "unrecognized_format" reads as an error/limitation of the tool.
#
# "destination_collision_stl_out" -> "Name already taken".
#
# **It must not say "Already extracted", which would be exactly
# backwards.** This reason is raised only when the CONTENT check has
# already run and NOT matched: planning/library_match.py hashes the
# archive's bytes, and a unit whose hash is in the library gets
# ALREADY_IN_LIBRARY and its own section instead (planning/dryrun.py
# suppresses this reason for exactly that case). All that is left when
# this fires is planning/collision.py's `destination_path.exists()` - a
# name, and nothing else.
#
# So the badge claimed the one thing the tool had just failed to
# establish. A reader wants to know whether only the names are identical
# or the packs are the same, and two different things under one name
# must not wear the label for the same thing twice.
#
# The content check is file by file (planning/content_verdict.py), so
# what is left when this fires is a pack on the name that holds none of
# the download's model files - still "a name, and nothing else", now
# measured.
_REASON_LABELS = {
    # The same words for the badge, the kind and the counts.
    "unrecognized_format": "Unrecognized item",
    "destination_collision_stl_out": "Name already taken",
    # "batch" is a word the page uses nowhere else.
    "duplicate_name_in_batch": "Same name as another download",
    # "Still being written" reads as something the tool did; the
    # operator wants the two words that say what is happening in their
    # download client.
    "still_being_written": "Still downloading",
    "incomplete_archive": "Incomplete download",
    # "Run cancelled" is the literal reading of the value and says the
    # wrong thing on a per-unit badge: the heading above the table
    # already says the run was stopped, and what this badge has to say
    # about THIS unit is that nothing happened to it.
    "run_cancelled": "Not reached",
    # Each row says why in its Description (pack_set_hold_sentences).
    "pack_set_incomplete": "Incomplete pack set",
    # The literal value names the tool's problem (it could not group the
    # file); what the operator needs told is the fact about their
    # download, which is that the other half of it is not here.
    "ungrouped_rar_volume": "Part of a split archive",
    "volumes_apart": "Volumes do not belong together",
    # What is wrong with the download, not the code's name for the
    # check.
    "incomplete_multipart_group": "Missing volume",
    "folder_archive_duplicate": "Folder and archive differ",
    "destination_collision_stl_tmp": "Same name as another download",
    "insufficient_free_space": "Not enough free space",
    "extraction_failure": "Could not be unpacked",
    "extraction_timeout": "Unpacking took too long",
    "precheck_error": "Could not be checked",
    "archive_tool_missing": "A program is missing",
    "password_protected": "Password-protected",
    "overlaps_a_pack": "Shares files with a pack",
    "library_not_writable": "Library cannot be written",
    "holds_no_model": "Holds no model",
}


#: What the pre-check and the run say of a download whose own name is not
#: UTF-8 and that the download folder would not rename
#: (planning/download_names.py): no unit, so no reason of
#: NeedsAttentionReason's, but a row under Attention required.
NAME_NOT_READ_LABEL = "Name not UTF-8"
NAME_NOT_READ = (
    "The name of this download is not UTF-8, and the download folder refused a new name. "
    "Rename the download yourself. The Logs page says why."
)


def reason_label(reason_value: str) -> str:
    """The short words a badge shows for a needs-attention reason.

    Public because planning/dryrun.py names a blocking unit's reason in
    the note it writes on that unit's pack-set siblings, and two places
    choosing their own words for the same state is how a report ends up
    calling one thing two things."""
    return _REASON_LABELS.get(reason_value, _humanize(reason_value))


# Plain-language explanations of each kind of item, behind Notes on the
# Prepare tab's line - what this kind of item actually *is*, in terms a
# non-technical user recognizes (not the internal classification name).
# Keyed by IntakeKind.value; every value has an entry.
_KIND_DESCRIPTIONS = {
    "single_archive": "One pack contained inside a single archive",
    "multipart_archive_group": "One pack contained inside one split archive (e.g. Part 1 + Part 2)",
    "loose_file_group": "3D model file(s) sitting directly in the download folder",
    "loose_directory": "A folder of files that need no unpacking. The folder becomes one pack.",
    "duplicate_pair": (
        "An archive and a folder with the same name. When the folder has every file of the archive, the run "
        "uses the folder. Otherwise you decide which one to keep."
    ),
    "orphan": "A file the tool can't use: not a 3D model and not an archive.",
}

#: A picture or video on its own is no Unrecognized item: a pack can have
#: it.
_PICTURE, _VIDEO = "Picture", "Video"
_MEDIA_DESCRIPTIONS = {
    _PICTURE: "A picture without a download of the same name.",
    _VIDEO: "A video without a download of the same name.",
}
#: The issue of one that no pack was chosen for.
NO_MATCHING_DOWNLOAD = "No matching download"

# Plain-language, action-oriented explanations for the "Needs-attention
# reasons" and "Attention required" tables' Description columns - what
# happened and, where there's something to do about it, what to actually
# do. This is the answer to "I'll be damned if I know what is expected of
# me" for a reason like "Not enough free space" shown with no context.
# Keyed by NeedsAttentionReason.value; every value has an entry.
#: An Unrecognized item's (?), beside its Delete…. A run leaves the file
#: where it is, so the sentence is all there is.
UNRECOGNIZED_HELP = (
    "The tool can't use this file. "
    "The run ignores the file, which stays in the download folder until it's deleted or moved elsewhere."
)

_REASON_DESCRIPTIONS = {
    "archive_tool_missing": (
        "The program that unpacks this kind of archive is not installed on the server, so the archive "
        "was not read. Install the program, then press Prepare again. A .rar file needs the non-free "
        "`unrar`, because `unrar-free` cannot read RAR5."
    ),
    "precheck_error": (
        "An error stopped the check of this download, and nothing was changed. The Logs page has the details."
    ),
    "ungrouped_rar_volume": (
        "This .rar file is one volume of a split archive, and the other volumes were not found. Download the "
        "missing volumes, or rename the volumes you have to end in .part1.rar, .part2.rar and so on. "
        "Then press Prepare again."
    ),
    "volumes_apart": (
        "Volumes of different archives have the same name. Nothing was changed. Put the volumes that belong "
        "together in one pack set, or download the archive again, then press Prepare again."
    ),
    "incomplete_multipart_group": (
        "One or more volumes of this archive are missing. Download the missing volumes, then press Prepare again."
    ),
    "unrecognized_format": "The tool can't use this file. Deal with it yourself in the download folder.",
    "folder_archive_duplicate": (
        "A folder and an archive have the same name and hold different files. Keep the one you want and remove "
        "the other, then press Prepare again."
    ),
    # Raised by a run only: each run extracts into a folder of its own,
    # where only a pack of the same run can hold the name.
    "destination_collision_stl_tmp": (
        "Another download of this run has the same name, so this download was skipped, and nothing was changed. "
        "Press Prepare again to import this download."
    ),
    # Deliberately short: what the pack with the name holds of this
    # download is on the ROW, as a note (planning/dryrun.py's
    # what_is_on_the_name). This is the sentence that is true of every
    # such download, and it says the one thing the old wording got wrong -
    # that this is a clash and not a repeat.
    "destination_collision_stl_out": (
        "The category already has a pack with this name, and that pack holds other models. Type another name "
        "for this download."
    ),
    # A row names the library (_row_reason_description), and its note
    # how much of it the pack holds and where.
    "overlaps_a_pack": "This pack contains some files also found in the library. Pick the appropriate action.",
    "holds_no_model": (
        "This download held no model, so the run deleted the download without importing it. The library is set "
        "to delete packs without a model, on its Junk page."
    ),
    "library_not_writable": (
        "The library chosen for this pack cannot be written now, so nothing was changed. Choose another library, "
        "or make this library writable and press Prepare again."
    ),
    "duplicate_name_in_batch": "Another download in this list makes a pack with the same name. Type another name.",
    # What is true of every such download; why its set cannot be built
    # yet is on its row (pack_set_hold_sentences).
    "pack_set_incomplete": "Its pack set cannot be built yet, so nothing in it was changed. Each row says why.",
    "run_cancelled": (
        "The run was stopped before this download, and nothing was changed. Run again to import this download."
    ),
    "already_in_library": "One pack in the library already has every file of this download.",
    "insufficient_free_space": (
        "A download needs space in the folder for unpacking, and then in its library. Free some space, then "
        "press Prepare again."
    ),
    "extraction_failure": "The archive could not be unpacked, and nothing was added to the library.",
    "extraction_timeout": (
        "Unpacking took longer than allowed, and nothing was added to the library. Run again. When the same "
        "happens again, raise OMNICHEST_EXTRACTION_TIMEOUT_SECONDS."
    ),
    # The section above these rows says that the run leaves them alone:
    # a report may list two hundred of them.
    "still_being_written": "This download is still arriving.",
    "incomplete_archive": (
        "Part of this download is missing. The download may still be running, paused or waiting for its turn."
    ),
    "password_protected": (
        "The tool has no password for this archive. Unpack the archive yourself, put the folder in the download "
        "folder and delete the archive. Then press Prepare again."
    ),
}


def format_size(num_bytes: int) -> str:
    """Human-readable size for the Planned units table's size columns -
    adaptive unit (B/KB/MB/GB/TB) rather than the Summary section's
    fixed GB, since a single small unit rendering as "0.00 GB" would be
    useless. 1000-based, as every size the tool writes is (one library
    was 897.72 GB in the task list and 964 GB in its statistics)."""
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1000 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.2f} {unit}"
        size /= 1000
    return f"{size:.2f} TB"


#: format_size_short's units and the decimals each is shown with.
_SHORT_UNITS = (("B", 0), ("KB", 0), ("MB", 1), ("GB", 1), ("TB", 2))


def format_size_short(num_bytes: int) -> str:
    """A size as a reader wants it: "1.09 TB, 641.3 GB, 814.2 MB, 659 KB"
    - the decimals a unit is worth. 1000-based, as format_size. A size
    that rounds up to 1,000 of its unit is written in the next one: "1.0
    GB", never "1000.0 MB"."""
    size = float(num_bytes)
    for index, (unit, places) in enumerate(_SHORT_UNITS):
        if index == len(_SHORT_UNITS) - 1 or round(size, places) < 1000:
            return f"{size:.{places}f} {unit}"
        size /= 1000
    raise AssertionError("unreachable")


def format_size_rounded(num_bytes: int) -> str:
    """A size in three figures, as the statistics page writes it: "14.7
    TB", "889 GB", "8.85 MB". 1000-based, as the two above: a
    library's total is read beside its share's size and free space, which
    a server and a disk's label count in 1,000s. A size that rounds up to
    1,000 of its unit is written in the next one."""
    if num_bytes < 1000:
        return f"{num_bytes} {'byte' if num_bytes == 1 else 'bytes'}"
    size = float(num_bytes)
    for unit in ("KB", "MB", "GB", "TB"):
        size /= 1000
        if unit == "TB" or size < 999.5:
            break
    places = 2 if size < 9.995 else 1 if size < 99.95 else 0
    return f"{size:,.{places}f} {unit}"


def format_elapsed(seconds: float) -> str:
    """MM:SS.mmm - e.g. "00:01.867". Shared by the live dry-run/run
    progress log lines (webui/routes_admin_jobs.py) and the post-run
    "Extracted units" table's Time column, so both read the same way."""
    minutes, sec = divmod(max(seconds, 0.0), 60)
    return f"{int(minutes):02d}:{sec:06.3f}"


def format_duration_coarse(seconds: float) -> str:
    """"3d 04h", "4h 12m", "12m 30s", "45s" - a duration a person reads
    at a glance, for spans that can run to days.

    Separate from format_elapsed rather than replacing it. That one is
    MM:SS.mmm because it times a single item, where the milliseconds are
    the interesting part; this one estimates the rest of a backfill,
    where "252:00.000" is technically the same information and useless.
    Deliberately never shows a unit smaller than the one below the
    largest, since precision it cannot support would only look
    authoritative.

    Days are written as days: a whole archive's printing time would read
    "2028h 52m", and the estimate of a large thumbnail backfill "144h
    30m left".
    """
    seconds = max(seconds, 0.0)
    days, rest = divmod(int(seconds), 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days}d {hours:02d}h"
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def format_duration_in_words(seconds: float) -> str:
    """"5 days, 11 hours", "3 hours, 5 minutes", "12 minutes" - the same
    two largest units as format_duration_coarse, spelled out, for a
    sentence rather than a column ("5 days, 11 hours left",
    pace.TIME_LEFT_BASIS after it; format_time_left says a time left).
    The smaller unit is left out when it is zero, and under a minute is
    "less than a minute": the estimate it says is not good to the second."""

    def unit(count: int, name: str) -> str:
        return f"{count} {name}" if count == 1 else f"{count} {name}s"

    seconds = max(seconds, 0.0)
    days, rest = divmod(int(seconds), 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    for big, big_name, small, small_name in ((days, "day", hours, "hour"), (hours, "hour", minutes, "minute")):
        if big:
            return unit(big, big_name) + (f", {unit(small, small_name)}" if small else "")
    return unit(minutes, "minute") if minutes else "less than a minute"


def format_time_left(seconds: float, ran_seconds: float | None) -> str:
    """A time left as every job says it: in words, and how it was worked
    out (pace.TIME_LEFT_BASIS) - "3 hours, 5 minutes left based on the
    last 30 minutes of work" - once the work it is taken over has gone on
    for half an hour, `ran_seconds`, and "3 hours, 5 minutes left" before
    (pace.left_words). The one place a time left is worded: six jobs'
    progress lines said "about 3h 04m left", their own way, and did not
    say what the time was taken over."""
    return f"{format_duration_in_words(seconds)} {pace.left_words(ran_seconds)}"


def format_speed(extracted_bytes: int, elapsed_seconds: float) -> str:
    """MB/s (1000-based, as format_size) for
    the Extracted units table's Transfer speed column - extracted size
    divided by real elapsed processing time. Guards against a zero/
    negative elapsed time or zero extracted bytes (e.g. a unit that was
    skipped rather than actually extracted) rather than raising or
    showing a meaningless value."""
    if elapsed_seconds <= 0 or extracted_bytes <= 0:
        return ""
    return f"{extracted_bytes / elapsed_seconds / 1e6:.2f} MB/s"


def _files(count: int) -> str:
    return "1 file" if count == 1 else f"{count:,} files"


def _original_name(unit) -> str:
    """The exact source filename for the "Original" column - the real
    filename including extension, unlike unit.display_name (deliberately
    extension-less: it's the sanitization input, e.g. an archive's stem
    or a directory's own name). For a multipart archive, the first
    part's filename alone is shown - listing every volume isn't useful
    here."""
    if unit.multipart is not None:
        return unit.multipart.parts[0].name
    return unit.sources[0].name


def _badge(text: str, css_class: str) -> str:
    return f'<span class="{css_class}">{html_lib.escape(text)}</span>'


def _kind_badge(kind_value: str) -> str:
    return _badge(_kind_label(kind_value), "badge badge-kind")


def _kind_description(kind_value: str) -> str:
    return _KIND_DESCRIPTIONS.get(kind_value, "")


def _media_label(unit) -> str:
    """Picture or Video for one on its own (is_cover_media), else ""."""
    if not is_cover_media(unit):
        return ""
    return _VIDEO if unit.sources[0].ext in VIDEO_SIDECAR_EXTS else _PICTURE


def _unit_badge(unit) -> str:
    """What a download is, in front of its name on every list."""
    media = _media_label(unit)
    return _badge(media, "badge badge-kind") if media else _kind_badge(unit.kind.value)


def _issue_labels(unit, reasons: Sequence[NeedsAttentionReason]) -> list[str]:
    """The issues of a download, a label for each reason it is held. A
    picture or video on its own has no issue beyond its pack set's while
    it is in one that cannot be built yet."""
    labels = []
    for reason in reasons:
        if reason is not NeedsAttentionReason.UNRECOGNIZED_FORMAT:
            labels.append(reason_label(reason.value))
        elif not is_cover_media(unit):
            labels.append(_orphan_type_label(unit))
        elif NeedsAttentionReason.PACK_SET_INCOMPLETE not in reasons:
            labels.append(NO_MATCHING_DOWNLOAD)
    return labels


def _issue_badges(unit, reasons: Sequence[NeedsAttentionReason]) -> str:
    """The Issue cell: a badge for each issue."""
    return " ".join(_badge(label, "badge badge-reason") for label in _issue_labels(unit, reasons))


def _reason_badge(reason_value: str) -> str:
    return _badge(reason_label(reason_value), "badge badge-reason")


#: The reasons that mean "this source has not finished downloading",
#: which the report separates out for the same reason it separates
#: already-in-library: on this installation there can be hundreds at
#: once, and none of them is a problem to solve.
_STILL_DOWNLOADING_REASONS = frozenset(
    {NeedsAttentionReason.STILL_BEING_WRITTEN, NeedsAttentionReason.INCOMPLETE_ARCHIVE}
)


def _is_still_downloading_only(reasons: list[NeedsAttentionReason]) -> bool:
    """True when every reason this unit carries is an unfinished
    download.

    "Only", exactly as _is_already_in_library_only means it: a unit that
    is also heading for a collision has a real problem too, and belongs
    where a human will read it.
    """
    return bool(reasons) and all(reason in _STILL_DOWNLOADING_REASONS for reason in reasons)


def _reason_description(reason_value: str) -> str:
    return _REASON_DESCRIPTIONS.get(reason_value, "")


def _is_run_cancelled_only(reasons: list[NeedsAttentionReason]) -> bool:
    """A unit the run never reached.

    Sole-reason, like the two predicates around it - though here that is
    a formality rather than a filter, since execution/runner.py
    synthesizes these results with exactly this one-element list and
    nothing else can produce the reason at all. Written the same way
    anyway, so all three read alike and none of them is the odd one out
    to reason about later.
    """
    return reasons == [NeedsAttentionReason.RUN_CANCELLED]


def _is_already_in_library_only(reasons: list[NeedsAttentionReason]) -> bool:
    """True only when ALREADY_IN_LIBRARY is a unit's SOLE reason - a unit
    that's already in the library AND has a real, separate problem (e.g.
    a genuine collision) still belongs in the ordinary "Attention
    required"/"Skipped units" listing, not this quiet bucket.
    ALREADY_IN_LIBRARY matches real, routine, already-handled units on
    every pre-check/run - without this split they'd drown "Attention
    required" in hundreds of non-problems over time."""
    return reasons == [NeedsAttentionReason.ALREADY_IN_LIBRARY]


def _split_unrecorded(report: RunReport) -> tuple[list[RealUnitResult], list[RealUnitResult]]:
    """Splits EXTRACTED results into (fully accepted, extracted but not
    recorded in library_db). The second bucket is a unit whose files are
    in stl_out but which has no packs row - a db conflict or hiccup
    while recording it (execution/runner.py sets error_detail there, and
    deliberately does NOT delete the source in that case).

    Left in "Extracted units" beside genuinely accepted ones, those
    units would leave no trace but a traceback in the log. They are
    moved OUT of that list rather than flagged inside it, so neither
    table can be misread."""
    # A download whose new files went into a pack already in the library
    # made no pack of its own: it has its own section, and
    # _added_to_packs is how both renderers find it.
    extracted = [r for r in report.results if r.outcome is RealUnitOutcome.EXTRACTED and not r.added_to]
    return [r for r in extracted if not r.error_detail], [r for r in extracted if r.error_detail]


def _added_to_packs(report: RunReport) -> list[RealUnitResult]:
    return [r for r in report.results if r.outcome is RealUnitOutcome.EXTRACTED and r.added_to]


def _in_library_summary(report: RunReport) -> str:
    """The Already in library count, and how many of them the run deleted
    - the one number on this report that is files gone from stl_dl
    without a pack to show for it."""
    deleted = sum(
        1 for r in report.results if r.source_deleted and _is_already_in_library_only(r.needs_attention_reasons)
    )
    count = report.summary.already_in_library_count
    return f"{count} ({deleted} deleted)" if deleted else str(count)


def _orphan_type_label(unit) -> str:
    """The file-type bucket ("Image", "Document", ...) for an orphan
    unit's single source file - shown in the "Attention required" table
    in place of the generic "Other files" reason badge, so a recognizable
    file type (a PNG, a PDF) reads as recognized rather than as a failure
    of the tool. Falls back to ORPHAN_DEFAULT_BUCKET for a genuinely
    unrecognized extension."""
    ext = unit.sources[0].ext if unit.sources else ""
    return ORPHAN_TYPE_BUCKETS.get(ext, ORPHAN_DEFAULT_BUCKET)


PLANNED_UNITS_ELEMENT_ID = "planned-units"

#: Where an edited name is posted. The unit_id goes in the path so the
#: form's only fields are the ones a person can change.
NAME_EDIT_URL = "/admin/import/units/{unit_id}/name"

#: The element one edit replaces: the box, its reset button and whatever
#: the last save had to say about the name. One cell, never the table
#: around it - see name_cell_id.
NAME_CELL_ID = "name-cell-{unit_id}"


def name_cell_id(unit_id: str) -> str:
    """Every edit targets its OWN cell.

    Reported: with one "use this name" button per row swapping the whole
    Planned units block, confirming any one name re-rendered every other
    box from the server's state - so several names typed before pressing
    anything came back as the names they had been. Nothing outside the
    cell being edited is touched now, and there is no button to press: a
    box saves itself when it is left (a `change` event), because changing
    one was never accidental.

    The packs are one table, so an edit moves no row to another table."""
    return NAME_CELL_ID.format(unit_id=unit_id)


#: Where an edited pack set is posted, and the cell it comes back into.
#: Same shape as the two above and for the same reasons - see
#: name_cell_id for why an edit may only ever replace its own cell.
PACK_SET_EDIT_URL = "/admin/import/units/{unit_id}/pack-set"
PACK_SET_CELL_ID = "pack-set-cell-{unit_id}"

#: The whole "Pack sets" section, replaced as a unit.
#: Unlike a name, a pack set is a statement about OTHER rows too - the
#: second archive to join one changes what the first one is waiting for -
#: so the cell edit swaps its own cell and this section out of band
#: (webui/routes_admin_precheck.py's set_unit_pack_set).
PACK_SETS_ELEMENT_ID = "pack-sets"

#: The one <datalist> every Pack set box offers, rendered inside the
#: section above so an out-of-band swap keeps it current. It is what
#: makes the second member of a set a pick rather than a retype, which
#: is the difference between grouping five archives and mistyping one.
PACK_SET_DATALIST_ID = "pack-set-names"

#: Where a whole set is renamed at once. Old and new both travel in the
#: body rather than the path: a set name is a folder name, so it can hold
#: spaces, "#" and "?" quite legally.
PACK_SET_RENAME_URL = "/admin/import/pack-sets/rename"

#: Where a whole set's category and tags are posted - the set's own row, for a
#: set that merges. The set name travels in the body for the reason the
#: rename's does.
PACK_SET_CATEGORY_URL = "/admin/import/pack-sets/category"
PACK_SET_TAGS_ADD_URL = "/admin/import/pack-sets/tags"
PACK_SET_TAGS_REMOVE_URL = "/admin/import/pack-sets/tags/remove"


def pack_set_key(name: str) -> str:
    """A set's name as something an element id can hold. The name itself
    is a folder name - spaces, "#", "?" and all - and an id with those in
    it is one no `#selector` can reach."""
    return hashlib.sha1(name.encode("utf-8")).hexdigest()[:12]


def pack_set_category_cell_id(name: str) -> str:
    return f"pack-set-category-{pack_set_key(name)}"


def pack_set_tags_cell_id(name: str) -> str:
    return f"pack-set-tags-{pack_set_key(name)}"


def pack_set_tag_chips_id(name: str) -> str:
    return f"pack-set-tag-chips-{pack_set_key(name)}"


def pack_set_tag_input_id(name: str) -> str:
    return f"pack-set-tag-input-{pack_set_key(name)}"


def pack_set_state_id(name: str) -> str:
    return f"pack-set-state-{pack_set_key(name)}"


#: Where a tag is added to, or taken off, one planned unit
#: (planning/pack_tags.py). Two routes rather than one with a mode,
#: because they are two different gestures with two different shapes:
#: adding comes from a text box and can be refused, removing comes from
#: a chip and cannot.
TAGS_ADD_URL = "/admin/import/units/{unit_id}/tags"
TAGS_REMOVE_URL = "/admin/import/units/{unit_id}/tags/remove"
TAGS_CELL_ID = "tags-cell-{unit_id}"
TAG_INPUT_ID = "tag-input-{unit_id}"
TAG_CHIPS_ID = "tag-chips-{unit_id}"


def tag_input_id(unit_id: str) -> str:
    return TAG_INPUT_ID.format(unit_id=unit_id)


def tag_chips_id(unit_id: str) -> str:
    return TAG_CHIPS_ID.format(unit_id=unit_id)

#: The vocabulary every Tags box offers. Rendered once per report, from
#: the tags the library already holds - the same `tag-vocabulary` idea
#: the pack page uses, and for the same reason: a household that types
#: its tags freehand grows four spellings of one word.
TAGS_DATALIST_ID = "precheck-tag-names"


#: Where a planned unit's category is posted (planning/pack_categories.py),
#: and the cell it comes back into.
CATEGORY_EDIT_URL = "/admin/import/units/{unit_id}/category"
CATEGORY_CELL_ID = "category-cell-{unit_id}"

#: The one <datalist> every Category box offers: `_UNSORTED` first, then
#: every category the library already holds. Rendered once per report,
#: for the reason the tag vocabulary is.
CATEGORY_DATALIST_ID = "precheck-category-names"


def pack_set_cell_id(unit_id: str) -> str:
    return PACK_SET_CELL_ID.format(unit_id=unit_id)


def category_cell_id(unit_id: str) -> str:
    return CATEGORY_CELL_ID.format(unit_id=unit_id)


def tags_cell_id(unit_id: str) -> str:
    return TAGS_CELL_ID.format(unit_id=unit_id)


#: What marks a rendered element as an htmx out-of-band swap - one this
#: response is replacing even though it is not what the request was sent
#: from. Both things that carry it are rendered inside the full report
#: too, where the marker would be a lie, so it is a parameter rather
#: than part of the markup.
_OOB = ' hx-swap-oob="true"'


@dataclass(frozen=True)
class RefusedName:
    """A name the operator just typed that was not accepted, carried back
    into the re-rendered table so the rejected text stays in the box it
    was typed into instead of being silently replaced by the old one."""

    unit_id: str
    attempted: str
    message: str


def _row_reason_description(
    up, reason: NeedsAttentionReason, *, editable: bool = False, libraries: PrecheckLibraries | None = None
) -> str:
    """One reason's description, as it reads on this row.

    The same as the reasons table's, except for a picture or video. One
    already placed in a pack set is unrecognised on its own - which is why
    the operator placed it - and "Manual action required" on it after the
    manual action was taken sent them looking for something to do; what it
    waits for is the set's note, under its box. One not placed yet can be,
    from its own row, and the row says where. An overlap names the library
    its pack is in."""
    if reason is NeedsAttentionReason.OVERLAPS_A_PACK and _overlapped_pack(up) is not None:
        library = libraries.containing(_overlapped_pack(up).stl_out_path) if libraries else None
        if library is not None:
            return (
                f"This pack contains some files also found in the library “{library.label}”. "
                "Pick the appropriate action."
            )
    if reason is NeedsAttentionReason.UNRECOGNIZED_FORMAT and up.cover_for:
        return (
            f"The run makes this {_media_label(up.unit).lower() or 'file'} the cover of the pack set "
            f"“{up.cover_for}” once the set can be built."
        )
    if reason is NeedsAttentionReason.UNRECOGNIZED_FORMAT and is_cover_media(up.unit):
        media = _media_label(up.unit).lower()
        if not editable:
            return f"No download has the name of this {media}, so the {media} stays in the download folder."
        return (
            f"No download has the name of this {media}. Choose a pack, and the run adds the {media} to that pack. "
            f"Without a choice, the {media} stays in the download folder."
        )
    return _reason_description(reason.value)


def _overlapped_pack(up):
    """The pack an overlapping download's files are partly in, or None."""
    verdict = up.content_verdict
    if verdict is None or verdict.verdict is not ContentMatch.OVERLAP:
        return None
    return verdict.pack


def _row_notes(up) -> tuple[list[str], str]:
    """An Attention required row's notes, and the line an overlap says
    under its sentence (as HTML, or "").

    An overlap waiting for the admin's choice says how much of it the pack
    holds and where, the pack a link to its page, opened beside the
    pre-check. Every other note is said as on any row."""
    pack = _overlapped_pack(up)
    if pack is None or NeedsAttentionReason.OVERLAPS_A_PACK not in up.needs_attention_reasons:
        return list(up.notes), ""
    verdict = up.content_verdict
    said = {content_verdict.overlap_note(verdict)}
    share = (
        f"<br>{esc(content_verdict.overlap_share(verdict))} "
        f'<a href="/packs/{pack.pack_id}" target="_blank" rel="noopener">{esc(content_verdict.pack_place(pack))}</a>.'
    )
    return [note for note in up.notes if note not in said], share


def is_cover_media(unit) -> bool:
    """A lone picture or video - what the "Cover of…" choice is for (and,
    by the same test, what can join a pack set as its cover)."""
    return (
        unit.kind is IntakeKind.ORPHAN
        and len(unit.sources) == 1
        and unit.sources[0].ext in COVER_IMAGE_EXTS | VIDEO_SIDECAR_EXTS
    )


def picture_of(up):
    """The file a pre-check row's picture is drawn from, or None: the
    first picture that arrived beside the download, or - for a lone
    picture or clip - the file itself, which IS what the row is about, or
    a loose model's own picture. One answer for the cell that shows it
    and the route that serves it
    (webui/routes_admin_precheck.planned_unit_cover)."""
    sidecars = up.unit.cover_images or up.unit.cover_videos
    if sidecars:
        return sidecars[0].file
    if is_cover_media(up.unit):
        return up.unit.sources[0]
    return own_picture(up.unit)


def own_picture(unit):
    """A loose model's picture, which is one of its download's own files:
    `TOM.3mf` and `TOM.jpg` are one LOOSE_FILE_GROUP, and only an
    archive's pictures are paired beside it as sidecars, so the Picture
    column said *No picture arrived* of `TOM.jpg`. The first of its files
    the scanner's rule reads as a still, else the first it reads as a
    clip, the still first, as for an archive."""
    if unit.kind is not IntakeKind.LOOSE_FILE_GROUP:
        return None
    kinds = [(source, sidecar_kind(source)) for source in unit.sources]
    for wanted in ("image", "video"):
        for source, kind in kinds:
            if kind == wanted:
                return source
    return None


def _deletable_alone(up) -> bool:
    """A file left alone that the run never deletes, which its own
    *Attention required* row can: Delete…, confirmed in a pop-up
    (webui/held_deletions.py). Not one still arriving, which is listed
    apart and has no Unrecognized item reason; and not one in a pack set
    - the set is waiting for it, and its box is where it is taken back
    out."""
    return (
        up.outcome is UnitOutcome.NEEDS_ATTENTION
        and up.unit.kind is IntakeKind.ORPHAN
        and NeedsAttentionReason.UNRECOGNIZED_FORMAT in up.needs_attention_reasons
        and not up.pack_set
    )


def deletable_picture(up) -> bool:
    """A lone picture or clip the admin can delete from its own row
    (asked, about a photo that belonged to no download): Delete… under
    its "Cover of…" box, the pop-up showing it."""
    return _deletable_alone(up) and is_cover_media(up.unit)


def deletable_unrecognized(up) -> bool:
    """An Unrecognized item the admin can delete from its own row:
    Delete… in its Description, beside a (?), the pop-up showing its
    name and size."""
    return _deletable_alone(up) and not is_cover_media(up.unit)


#: Where a "Cover of…" choice is posted (planning/cover_choices.py), and
#: the cell it comes back into.
COVER_OF_EDIT_URL = "/admin/import/units/{unit_id}/cover-of"
COVER_OF_CELL_ID = "cover-of-cell-{unit_id}"


def cover_of_cell_id(unit_id: str) -> str:
    return COVER_OF_CELL_ID.format(unit_id=unit_id)


def cover_candidates(report: DryRunReport) -> list[tuple[str, str]]:
    """(unit_id, name) of every download in this pre-check that a picture
    can be put with: each one that becomes a pack, or adds to one. Not a
    download the library already holds - the run deletes that one - and
    not another loose picture. Alphabetical, as the tables are."""
    return sorted(
        (
            (up.unit.unit_id, up.unit.display_name)
            for up in report.unit_plans
            if up.unit.kind is not IntakeKind.ORPHAN
            and not _is_already_in_library_only(up.needs_attention_reasons)
        ),
        key=lambda c: c[1].lower(),
    )


def render_cover_of_cell(
    unit_id: str,
    picture: str,
    *,
    candidates: Sequence[tuple[str, str]],
    chosen: str,
    csrf_token: str,
    refused: str = "",
    left: bool = False,
) -> str:
    """Which pack a picture the scan could not place belongs to: every
    download this pre-check lists, as one box that saves itself on
    change, like every other pre-check cell. Choosing nothing takes the
    choice back, or the scan's match: `left`, the (i) says the run
    leaves the picture in the download folder.

    What the run does with it is behind an (i) right of the box, shown
    on hover or focus, where it was a line under the box; a refusal
    stays a line, since it says the choice was not saved.

    The choice is stored, not acted on here: the next scan - the run's
    own, or another pre-check - attaches the picture to that download as
    if it had arrived beside it under its name, and the line under the
    box says so. A select, which a browser only posts on change with
    JavaScript: with it off, the small button under <noscript> posts the
    same form."""
    url = esc(COVER_OF_EDIT_URL.format(unit_id=unit_id))
    cell_id = esc(cover_of_cell_id(unit_id))
    names = dict(candidates)
    current = chosen if chosen in names else ""
    options = [("", "Choose a pack…"), *candidates]
    rendered = "".join(
        f'<option value="{esc(value)}"{" selected" if value == current else ""}>{esc(label)}</option>'
        for value, label in options
    )
    said = ""
    if current and not refused:
        said = f"The run adds this file to “{esc(names[current])}”."
    elif left and not refused:
        said = "The run leaves this file in the download folder."
    info = (
        '<span class="help cover-of-info">'
        f'<button type="button" class="help-mark" aria-label="What the run does with this file" '
        f'aria-describedby="cover-of-info-{esc(unit_id)}">i</button>'
        f'<span class="help-text" id="cover-of-info-{esc(unit_id)}" role="tooltip">{said}</span>'
        "</span>"
        if said
        else ""
    )
    cell = [
        f'<div class="name-cell-wrap" id="{cell_id}">',
        f'<form class="name-cell-form" method="post" action="{url}"'
        f' hx-post="{url}" hx-trigger="change" hx-target="#{cell_id}" hx-swap="outerHTML">',
        f'<input type="hidden" name="csrf_token" value="{esc(csrf_token)}">',
        f'<span class="cover-of-line"><select name="target" class="overlap-choice"'
        f' id="cover-of-input-{esc(unit_id)}" aria-label="The pack {esc(picture)} belongs to">'
        f"{rendered}</select>{info}</span>",
        '<noscript><button type="submit">Save</button></noscript>',
        "</form>",
    ]
    if refused:
        cell.append(f'<p class="name-cell-error" role="alert">{esc(refused)}</p>')
    cell.append("</div>")
    return "".join(cell)


def placed_pictures(report: DryRunReport) -> list[tuple[str, str, object, bool]]:
    """(the picture's unit_id, its file name, the plan it was added to,
    whether the scan matched it by name) for every picture a "Cover of…"
    choice attached in this scan, or the scan put there by its name
    (`Sidecar.suggested`)."""
    return [
        (unit_id_of((sidecar.file,)), sidecar.file.name, up, sidecar.suggested)
        for up in report.unit_plans
        for sidecar in (*up.unit.cover_images, *up.unit.cover_videos)
        if sidecar.by_hand or sidecar.suggested
    ]


def render_placed_pictures_html(
    report: DryRunReport, *, editable: bool, csrf_token: str, cover_choices: dict[str, str]
) -> str:
    """The pictures this scan attached to a download because the operator
    said so, or because a picture's name only fits that download while
    the name says no picture - their own section, since their rows left
    Attention required and nothing else on the page would say where they
    went. The choice stays editable here, so it can be moved or taken
    back: a matched one's box shows its download until then, and says so
    under the picture's name."""
    placed = placed_pictures(report)
    if not placed:
        return ""
    candidates = cover_candidates(report) if editable else []
    parts = [
        '<section class="report-section">',
        f"<h4>Pictures added to a pack ({len(placed)})</h4>",
        '<p class="meta">The run adds each picture to its pack, then deletes the picture from the '
        "download folder.</p>",
        '<div class="table-scroll"><table class="report-table">',
        "<tr><th>Picture</th><th>Into the pack of</th>" + ("<th>Action</th>" if editable else "") + "</tr>",
    ]
    for unit_id, name, up, matched in placed:
        into = f"{_unit_badge(up.unit)} {esc(up.unit.display_name)}"
        action = ""
        if editable:
            action = "<td>" + render_cover_of_cell(
                unit_id,
                name,
                candidates=candidates,
                chosen=cover_choices.get(unit_id, up.unit.unit_id if matched else ""),
                csrf_token=csrf_token,
                left=cover_choices.get(unit_id) == "",
            ) + "</td>"
        how = '<br><span class="meta">Matched by its name.</span>' if matched else ""
        parts.append(f"<tr><td>{esc(name)}{how}</td><td>{into}</td>{action}</tr>")
    parts.append("</table></div>")
    parts.append("</section>")
    return "\n".join(parts)


#: What the page says once the server no longer holds the pre-check it
#: was drawn from. Revealed by base.html, which asks PRECHECK_HELD_URL;
#: hidden until then.
PRECHECK_GONE_TEXT = (
    "The server no longer has what Prepare found. It was restarted, or another job has run since. "
    "Your names, categories, tags and choices are saved: press Prepare to continue."
)

#: Where the page asks whether its pre-check is still the one the server
#: holds - by the moment it was generated, which no two pre-checks share.
PRECHECK_HELD_URL = "/admin/import/precheck/held"


def precheck_id(report: DryRunReport) -> str:
    """The id a page's pre-check is known by: when it was generated."""
    return report.generated_at.isoformat()


def _report_open(report: DryRunReport, *, editable: bool) -> str:
    """The report's opening tag - and, for the editable one the WebUI
    serves, the pre-check it was drawn from and the line that says so
    once the server no longer has it.

    WHY THE PAGE HAS TO ASK. A pre-check lives only in the server's memory,
    so a restart loses it, and a server can restart under an open page.
    Every edit on it answers "That pre-check result is gone", in its cell;
    but a picture the browser had not cached would come back 404 and close
    the Cover column's panel, with nothing on the page to say why."""
    if not editable:
        return '<div class="report">'
    return (
        f'<div class="report" data-precheck="{esc(precheck_id(report))}"'
        f' data-precheck-url="{esc(PRECHECK_HELD_URL)}">'
        f'<p class="precheck-gone" role="alert" hidden>{esc(PRECHECK_GONE_TEXT)}</p>'
    )


#: What the hover panel says for a pre-check picture that will not load,
#: until the server's own reason arrives - base.html asks the same URL and
#: shows its `detail`, which is the sentence that says whether a new
#: pre-check helps (webui/routes_admin_precheck.py). Kept neutral for that
#: reason: a new pre-check would not help with a `.jpg` that is really a
#: video.
COVER_MISSING_TEXT = "Picture not available."


def _held_back(report: DryRunReport) -> tuple[list, list, list]:
    """The downloads Prepare holds back, in the report's three sections:
    already in the library, still downloading, and Attention required.

    Still downloading is a section of its own rather than a badge inside
    Attention required. A download queue can put 200 of these in one
    report, and four real problems underneath them would never be read."""
    held = [up for up in report.unit_plans if up.outcome is UnitOutcome.NEEDS_ATTENTION]
    already_in_library = [up for up in held if _is_already_in_library_only(up.needs_attention_reasons)]
    still_downloading = [up for up in held if _is_still_downloading_only(up.needs_attention_reasons)]
    needs_attention = [
        up
        for up in held
        if not _is_already_in_library_only(up.needs_attention_reasons)
        and not _is_still_downloading_only(up.needs_attention_reasons)
    ]
    return already_in_library, still_downloading, needs_attention


def render_dry_run_summary_html(report: DryRunReport) -> str:
    """The Summary the Prepare tab's (i) shows on hover: the report's
    counts, *Items* where it said *Dataset items*. Under the Attention
    required line, its downloads counted by issue, where a table of their
    own was, called *Needs-attention reasons*. The kinds of download,
    which were the Items line's notes, are behind Notes beside it
    (render_dry_run_notes_html)."""
    s = report.summary
    rows = [
        ("Duration", format_elapsed(report.elapsed_seconds)),
        ("Items", s.total_units),
        ("Planned", s.planned_count),
        *([("Adding to existing packs", s.adding_count)] if s.adding_count else []),
        *([("Holding no model", s.no_model_count)] if s.no_model_count else []),
        ("Already in library", s.already_in_library_count),
        ("Still downloading", s.still_downloading_count),
        ("Attention required", s.needs_attention_count + len(report.names_not_read)),
        ("Total size", format_size(s.total_dataset_size_bytes)),
        ("Estimated unpacked size", format_size(s.total_estimated_extracted_bytes)),
    ]
    parts = ['<table class="report-table report-table-kv pipeline-summary-table"><tbody>']
    for label, value in rows:
        parts.append(f"<tr><th>{label}</th><td>{value}</td></tr>")
        issues = attention_issues(report) if label == "Attention required" else []
        if issues:
            counted = ", ".join(f"{esc(issue)}: {count}" for issue, count in issues)
            parts.append(f'<tr class="pipeline-summary-issues"><td colspan="2">{counted}</td></tr>')
    parts.append("</tbody></table>")
    return "".join(parts)


def attention_issues(report: DryRunReport) -> list[tuple[str, int]]:
    """The downloads under Attention required, counted by issue, the
    issues as their badges name them: most first, then by name. A
    download with two issues counts under each."""
    counted: Counter[str] = Counter()
    for up in _held_back(report)[2]:
        counted.update(_issue_labels(up.unit, up.needs_attention_reasons))
    if report.names_not_read:
        counted[NAME_NOT_READ_LABEL] += len(report.names_not_read)
    return sorted(counted.items(), key=lambda kv: (-kv[1], kv[0]))


def render_dry_run_notes_html(report: DryRunReport) -> str:
    """What Notes on the Prepare tab's line shows on hover: the kinds of
    download Prepare found, each with its count and what it is - the
    Items line's notes before, and a breakdown table before that. A
    picture or video on its own is counted apart from the Unrecognized
    items."""
    media = Counter(label for up in report.unit_plans if (label := _media_label(up.unit)))
    kinds = []
    for kind, count in sorted(report.summary.by_kind.items(), key=lambda kv: kv[0].value):
        if kind is IntakeKind.ORPHAN:
            count -= media.total()
        if count:
            kinds.append((_kind_label(kind.value), count, _kind_description(kind.value)))
    kinds += [(label, media[label], said) for label, said in _MEDIA_DESCRIPTIONS.items() if media[label]]
    items = "".join(
        f"<li><strong>{esc(label)}: {count}</strong><br>{esc(said)}</li>" for label, count, said in kinds
    )
    return f'<ul class="pipeline-notes-list">{items}</ul>' if items else ""


def render_dry_run_html(
    report: DryRunReport,
    *,
    editable: bool = False,
    csrf_token: str = "",
    refused: RefusedName | None = None,
    warnings: dict[str, str] | None = None,
    pack_set_refused: RefusedName | None = None,
    pack_set_rename_error: str = "",
    tag_errors: dict[str, str] | None = None,
    tag_vocabulary: Sequence[str] = (),
    category_vocabulary: Sequence[str] = (),
    cover_choices: dict[str, str] | None = None,
    deletion_states: dict | None = None,
) -> str:
    """WebUI-facing table rendering of a DryRunReport (architecture.md, "How a page
    is built" - the admin pipeline dashboard's dry-run/run output was a single
    dense pre-formatted text blob, unreadable once stl_dl holds hundreds of real
    units - e.g. `[single_archive] name -> name (-> path)` all run together on one
    line). CLI output (render_text) is untouched; this is purely an alternate
    presentation of the same DryRunReport for the browser. All unit/path text is
    user data taken straight from real filenames (which do contain "&", accents,
    emoji, etc. in real downloads) and is escaped accordingly.

    `editable` turns each planned unit's Renamed cell into a box the
    operator can type in - see render_planned_units_html. Off by default
    so the renderer stays a pure presentation of the report: the boxes
    are forms that post to a route, and only the admin dashboard has one.
    They carry `csrf_token` because they are real forms that have to work
    with JavaScript off, which means this HTML has to be built per
    request rather than once when the job finishes."""
    # The Summary and the kinds of download are on the Prepare tab's line,
    # behind its (i) and its Notes: render_dry_run_summary_html,
    # render_dry_run_notes_html.
    parts: list[str] = [_report_open(report, editable=editable)]

    # The Pack set column, on the needs-attention tables as well as the
    # planned ones. Required by the hold rule rather than tidy: a set is
    # only built when every member is ready, so the archive that is still
    # downloading has to be joinable BEFORE it is - otherwise a set can
    # never be arranged in advance, which is the one moment the operator
    # has every archive in front of them. Only when the report is
    # editable at all: the stored, uneditable copy shows what the scan
    # found and has no forms in it.
    set_notes = pack_set_notes(report)

    def set_cell(up) -> str:
        if not editable:
            return ""
        return "<td>" + _pack_set_cell(
            up,
            editable=editable,
            csrf_token=csrf_token,
            refused=pack_set_refused,
            note=set_notes.get(up.unit.unit_id, ""),
        ) + "</td>"

    set_header = "<th>Pack set</th>" if editable else ""
    # What Delete now has made of each download so far (webui/
    # held_deletions.py), for the rows of both tables that offer it.
    deletion_states = deletion_states or {}

    already_in_library, still_downloading, needs_attention = _held_back(report)

    # A section with nothing in it is not rendered at all. "Still
    # downloading or incomplete (0) — None." is four lines saying
    # nothing happened, three times over, above the one section that has
    # something to say. The Summary at the top already carries every one
    # of these counts, so nothing is lost by the silence.
    if still_downloading:
        parts.append('<section class="report-section">')
        parts.append(f"<h4>Still downloading or incomplete ({len(still_downloading)})</h4>")
        parts.append(
            '<p class="meta">The run leaves these downloads alone. Press Prepare again when they '
            "have finished.</p>"
        )
        parts.append('<div class="table-scroll"><table class="report-table">')
        parts.append(f"<tr><th>Item</th><th>State</th>{set_header}<th>Note</th></tr>")
        for up in still_downloading:
            item = f"{_unit_badge(up.unit)} {esc(up.unit.display_name)}"
            state = " ".join(_reason_badge(r.value) for r in up.needs_attention_reasons)
            # The reason's own description, the way Attention required
            # has always carried it. It used to live only in the
            # aggregate count table above, which is no longer rendered
            # for a small batch - and the wording matters more here than
            # anywhere: the common cause on this installation is a paused
            # or queued download, and a report that says "damaged"
            # invites somebody to delete a 2 GB archive that is merely
            # waiting its turn.
            descs = " ".join(
                dict.fromkeys(_reason_description(r.value) for r in up.needs_attention_reasons)
            )
            note = esc(" ".join([*([descs] if descs else []), *up.notes]))
            parts.append(
                f'<tr><td>{item}</td><td>{state}</td>{set_cell(up)}'
                f'<td class="report-desc">{note}</td></tr>'
            )
        parts.append("</table></div>")
        parts.append("</section>")

    if already_in_library:
        parts.append('<section class="report-section">')
        parts.append(f"<h4>Already in library ({len(already_in_library)})</h4>")
        # Said above the table, once, because it is the one thing on this
        # page a run does to a file nobody chose anything for - and said
        # again on each row, in the Action cell, which is where a reader
        # looks for it.
        if any(deleted_as_already_held(up) for up in already_in_library):
            parts.append(
                '<p class="meta">The run compares every file with the pack (SHA-256), and deletes the download '
                "only when all of them are the same. Delete now does the same at once.</p>"
            )
        if any(up.same_archive is not None for up in already_in_library):
            parts.append(
                '<p class="meta">A pack may lack files of the archive it was made from. The run keeps such '
                "an archive, unless you check Delete in the run.</p>"
            )
        parts.append('<div class="table-scroll"><table class="report-table">')
        action_header = "<th>Action</th>" if editable else ""
        parts.append(f"<tr><th>Item</th>{set_header}{action_header}<th>Note</th></tr>")
        for up in already_in_library:
            item = f"{_unit_badge(up.unit)} {esc(up.unit.display_name)}"
            note = esc(" ".join(up.notes)) if up.notes else ""
            action = (
                "<td>"
                + render_deletion_cell(
                    up, csrf_token=csrf_token, state=deletion_states.get(up.unit.unit_id)
                )
                + "</td>"
                if editable
                else ""
            )
            parts.append(
                f'<tr><td>{item}</td>{set_cell(up)}{action}<td class="report-desc">{note}</td></tr>'
            )
        parts.append("</table></div>")
        parts.append("</section>")

    # What the operator can do about a row, in the row: say whether a
    # download that overlaps a pack is more of it or a pack of its own,
    # and give a download whose name another pack has a new one - in the
    # Pack name cell the planned rows have. Only when some row has
    # something to do.
    cover_choices = cover_choices or {}
    candidates = cover_candidates(report) if editable else []

    def deleted(up) -> bool:
        state = deletion_states.get(up.unit.unit_id)
        return state is not None and state.status == "deleted"

    def action_cell(up) -> str:
        cells = []
        # A picture already deleted from its row has nothing left to put
        # with a pack - only the line saying it went.
        if is_cover_media(up.unit) and not up.pack_set and candidates and not deleted(up):
            cells.append(
                render_cover_of_cell(
                    up.unit.unit_id,
                    up.unit.display_name,
                    candidates=candidates,
                    chosen=cover_choices.get(up.unit.unit_id, ""),
                    csrf_token=csrf_token,
                )
            )
        verdict = up.content_verdict
        if verdict is not None and verdict.verdict is ContentMatch.OVERLAP and verdict.pack is not None:
            cells.append(render_overlap_cell(up, csrf_token=csrf_token, libraries=report.libraries))
        if NeedsAttentionReason.LIBRARY_NOT_WRITABLE in up.needs_attention_reasons and report.libraries:
            # The hold is answered where it is said: choose a library that can
            # be written.
            cells.append(render_library_cell(up, libraries=report.libraries, csrf_token=csrf_token))
        if held_by_its_name(up):
            cells.append(render_name_cell(up, csrf_token=csrf_token, refused=refused))
        if deletable_picture(up):
            cells.append(
                render_deletion_cell(up, csrf_token=csrf_token, state=deletion_states.get(up.unit.unit_id))
            )
        return "".join(cells)

    with_actions = editable and any(action_cell(up) for up in needs_attention)
    action_header = "<th>Action</th>" if with_actions else ""
    # The Planned tables' Cover column, here too: a picture nothing could
    # place is judged by looking at it, and so is a download held for a
    # reason. Only when some row has a picture, and WebUI only, as there.
    with_pictures = editable and any(picture_of(up) is not None for up in needs_attention)
    picture_header = "<th>Picture</th>" if with_pictures else ""

    held_sets = {plan.name: plan for plan in report.pack_sets if not plan.ready}
    if needs_attention or report.names_not_read:
        parts.append('<section class="report-section">')
        parts.append(f"<h4>Attention required ({len(needs_attention) + len(report.names_not_read)})</h4>")
        parts.append('<div class="table-scroll"><table class="report-table">')
        parts.append(
            f"<tr><th>Item</th>{picture_header}<th>Issue</th>{set_header}{action_header}"
            "<th>Description</th></tr>"
        )
        for up in needs_attention:
            item = f"{_unit_badge(up.unit)} {esc(up.unit.display_name)}"
            picture = _cover_cell(up, deleted=deleted(up)) if with_pictures else ""
            reasons = _issue_badges(up.unit, up.needs_attention_reasons)
            # An Unrecognized item's sentence is its (?), beside its
            # Delete…, when the page offers one.
            deleting_here = editable and deletable_unrecognized(up) and not deleted(up)
            descs = " ".join(
                dict.fromkeys(
                    _row_reason_description(up, r, editable=editable, libraries=report.libraries)
                    for r in up.needs_attention_reasons
                    if r is not NeedsAttentionReason.PACK_SET_INCOMPLETE
                    and not (deleting_here and r is NeedsAttentionReason.UNRECOGNIZED_FORMAT)
                )
            )
            # Why its set is held, from the set's plan as it is now: the
            # whole Description of a download held only for it, and
            # after its own reason's for the member the set waits for.
            if up.pack_set in held_sets:
                why = pack_set_hold_sentences(held_sets[up.pack_set], up.unit.unit_id)
                descs = f"{descs} {why}".strip() if why else descs
            notes, share = _row_notes(up)
            # e.g. verify_duplicate_pair's "archive contains N file(s) not
            # present in the folder" - explains why THIS unit didn't
            # auto-resolve the way another one of the same reason might
            # have.
            extra = " ".join(notes)
            if share:
                # An overlap's share right under its sentence, what decides
                # it; any other note under that.
                described = esc(descs) + share + (f"<br>{esc(extra)}" if extra else "")
            else:
                described = esc(f"{descs} {extra}".strip())
            if deleted(up):
                # What the run would have done with it is no longer true.
                described = esc("Deleted from the download folder.")
            elif deleting_here:
                described = (
                    render_deletion_cell(up, csrf_token=csrf_token, state=deletion_states.get(up.unit.unit_id))
                    + described
                )
            action = f"<td>{action_cell(up)}</td>" if with_actions else ""
            parts.append(
                f'<tr><td>{item}</td>{picture}<td>{reasons}</td>{set_cell(up)}{action}'
                f'<td class="report-desc">{described}</td></tr>'
            )
        # A download whose name no unit could hold: nothing to choose
        # for it, so its other cells are empty.
        empty = "<td></td>"
        for name in report.names_not_read:
            parts.append(
                f"<tr><td>{esc(name)}</td>{empty if with_pictures else ''}"
                f'<td>{_badge(NAME_NOT_READ_LABEL, "badge badge-reason")}</td>'
                f"{empty if editable else ''}{empty if with_actions else ''}"
                f'<td class="report-desc">{esc(NAME_NOT_READ)}</td></tr>'
            )
        parts.append("</table></div>")
        parts.append("</section>")

    adding = [up for up in report.unit_plans if up.outcome is UnitOutcome.PLANNED and up.adds_to is not None]
    if adding:
        parts.append(render_adding_html(adding, editable=editable, csrf_token=csrf_token))

    no_model = [up for up in report.unit_plans if deleted_as_holding_no_model(up)]
    if no_model:
        parts.append(render_no_model_html(no_model, editable=editable, set_cell=set_cell))

    parts.append(
        render_placed_pictures_html(report, editable=editable, csrf_token=csrf_token, cover_choices=cover_choices)
    )

    # The Pack sets section is the last thing in this one, below every
    # other section.
    parts.append(
        render_planned_units_html(
            report,
            editable=editable,
            csrf_token=csrf_token,
            refused=refused,
            warnings=warnings,
            pack_set_refused=pack_set_refused,
            tag_errors=tag_errors,
            tag_vocabulary=tag_vocabulary,
            category_vocabulary=category_vocabulary,
            pack_set_rename_error=pack_set_rename_error,
        )
    )

    parts.append("</div>")
    return "\n".join(parts)


def held_by_its_name(up) -> bool:
    """A row in Attention required that a new name can plan: a pack in the
    library has its name, or another download in this pre-check does. It
    gets the Pack name box the planned rows have."""
    return (
        up.outcome is UnitOutcome.NEEDS_ATTENTION
        and up.destination is not None
        and any(r in SETTLED_BY_A_NAME for r in up.needs_attention_reasons)
    )


def render_name_cell(
    up,
    *,
    csrf_token: str,
    refused: RefusedName | None = None,
    warning: str = "",
    status: str = "",
    oob: bool = False,
) -> str:
    """One editable Renamed cell, standalone, so a save can swap exactly
    the cell it belongs to (name_cell_id) and nothing else on the page.

    No submit button. The box posts itself on `change` - which the
    browser fires when the box is left or Enter is pressed, and only when
    the value actually differs from what was in it. `submit` is on the
    trigger too so htmx handles the Enter-key submission rather than
    letting the browser navigate away; hx-sync collapses the two into one
    request when Enter fires both.

    With JavaScript off it is still a real form (architecture.md, "How a page is built"
    - decided), and a form whose only field is one text box submits on
    Enter with no button at all. The reset button is a second form for
    the reason it always was: with two submit buttons in one form the
    browser's implicit submission picks the first one, which would reset
    the name just typed.

    `warning` is a name that IS stored but is already spoken for - it reads as a
    warning rather than a refusal because the run is what acts on it, by skipping the
    unit and saying so (planning/dryrun.find_duplicate_destinations, and the two
    destination-collision checks). `refused` is the other half: a name that is not a
    legal folder name at all - or, on a row whose name clashed, one another pack has
    too - so nothing was stored and the typed text is kept in the box to be corrected.
    `status` is a plain word that the save did what it was for."""
    url = esc(NAME_EDIT_URL.format(unit_id=up.unit.unit_id))
    cell_id = esc(name_cell_id(up.unit.unit_id))
    # Both forms answer into the same one cell. The box's form listens for
    # `change` as well as `submit`; the reset form has nothing to change,
    # so it keeps htmx's default trigger for a form, which is submit.
    into_the_cell = f' hx-post="{url}" hx-target="#{cell_id}" hx-swap="outerHTML"'
    swap = f' hx-trigger="change, submit" hx-sync="this:replace"{into_the_cell}'
    token = f'<input type="hidden" name="csrf_token" value="{esc(csrf_token)}">'
    rejected = refused if refused is not None and refused.unit_id == up.unit.unit_id else None
    name = up.destination.stl_tmp_folder_name
    value = rejected.attempted if rejected is not None else name
    classes = ["name-cell-input"]
    if up.destination.hand_set:
        classes.append("is-hand-set")
    if rejected is not None:
        classes.append("is-invalid")

    cell = [
        f'<div class="name-cell-wrap" id="{cell_id}"{_OOB if oob else ""}>',
        '<div class="name-cell">',
        f'<form class="name-cell-form" method="post" action="{url}"{swap}>',
        token,
        # The id is what makes the box survive its own swap: htmx puts
        # focus and the caret back on the element carrying the same id
        # after a swap, and without one, pressing Enter would leave the
        # person typing into nothing.
        f'<input type="text" id="name-input-{esc(up.unit.unit_id)}" name="new_name"'
        f' class="{" ".join(classes)}" value="{esc(value)}"'
        f' aria-label="Pack name for {esc(_original_name(up.unit))}"'
        f' autocomplete="off" spellcheck="false"'
        f'{' aria-invalid="true"' if rejected is not None else ""}>',
        "</form>",
    ]
    if up.destination.hand_set:
        # Only offered once there is something to undo. Emptying the box
        # does the same thing; this says so without a caption.
        cell.append(
            f'<form class="name-cell-form name-cell-reset-form" method="post" action="{url}"'
            f'{into_the_cell}>'
            f'{token}<input type="hidden" name="reset" value="1">'
            '<button type="submit" class="name-cell-reset" title="Restore the automatic name"'
            ' aria-label="Restore the automatic name">&#x21ba;</button></form>'
        )
    cell.append("</div>")
    if rejected is not None:
        cell.append(f'<p class="name-cell-error" role="alert">{esc(rejected.message)}</p>')
    elif warning:
        cell.append(f'<p class="name-cell-warning" role="status">{esc(warning)}</p>')
    elif status:
        cell.append(f'<p class="name-cell-note" role="status">{esc(status)}</p>')
    cell.append("</div>")
    return "".join(cell)


#: Where an overlap choice is posted (planning/overlap_choices.py), and
#: the cell it comes back into.
OVERLAP_EDIT_URL = "/admin/import/units/{unit_id}/overlap"
OVERLAP_CELL_ID = "overlap-cell-{unit_id}"


def overlap_cell_id(unit_id: str) -> str:
    return OVERLAP_CELL_ID.format(unit_id=unit_id)


def overlap_choice_of(up) -> str:
    """The choice a plan is carrying: "add", "import", or "" while it
    waits. Read off the plan the pre-check made, so the cell shows what
    the run would do."""
    verdict = up.content_verdict
    if up.adds_to is not None:
        return "add"
    if (
        verdict is not None
        and verdict.verdict is ContentMatch.OVERLAP
        and NeedsAttentionReason.OVERLAPS_A_PACK not in up.needs_attention_reasons
    ):
        return "import"
    return ""


#: Where an overlap cell is drawn: "" for the Action cell of an
#: Attention required or Adding row, PLANNED_ROW for under the Pack name
#: box of a planned row that came from "Import it as its own pack".
PLANNED_ROW = "planned"


def becomes_its_own_pack(up) -> bool:
    """Whether this download will be a pack of its own as the plan stands -
    planned, with a folder to land in, and not adding its files to a pack
    already in the library. Exactly the rows a category or a tag can be
    given (webui/routes_admin_precheck._unit_that_becomes_a_pack)."""
    return (
        up.outcome is UnitOutcome.PLANNED
        and up.destination is not None
        and up.adds_to is None
        and not deleted_as_holding_no_model(up)
    )


def render_overlap_cell(
    up, *, csrf_token: str, refused: str = "", oob: bool = False, placed: str = "", libraries=None
) -> str:
    """The two things a download that overlaps a pack can become - more of
    that pack, or a pack of its own - as one box that saves itself on
    change, like every other pre-check cell. Nothing happens to the
    download until one is chosen, and choosing nothing again takes a
    choice back.

    A select, which a browser only posts on change with JavaScript: with
    it off, the small button under <noscript> posts the same form.

    IMPORTED, IT GETS A CATEGORY AND TAGS RIGHT HERE. The choice moves the
    row into the Planned tables, but only on the next page load -
    redrawing them at once would throw away whatever is typed into their
    other boxes. So until then this cell carries the row's own Category
    and Tags boxes under the choice: the same cells, saved to the same
    files, which the Planned row shows once the page is reloaded.

    `placed` is PLANNED_ROW when the cell sits under a planned row's Pack
    name box (the same choice, still changeable there). That row has its
    own Category and Tags columns, so the cell carries no boxes, and it
    says where it is in the form so the answer to a change can update
    those columns instead.

    `libraries` are the pre-check's (DryRunReport.libraries): with two or
    more a new pack can go to, the boxes include the row's Library."""
    verdict = up.content_verdict
    pack = verdict.pack
    url = esc(OVERLAP_EDIT_URL.format(unit_id=up.unit.unit_id))
    cell_id = esc(overlap_cell_id(up.unit.unit_id))
    current = overlap_choice_of(up)
    options = [
        ("", "Choose an action…"),
        ("add", f"Add the new files to “{pack.name}”"),
        ("import", "Import it as its own pack"),
    ]
    rendered = "".join(
        f'<option value="{value}"{" selected" if value == current else ""}>{esc(label)}</option>'
        for value, label in options
    )
    where = f'<input type="hidden" name="placed" value="{PLANNED_ROW}">' if placed == PLANNED_ROW else ""
    cell = [
        f'<div class="name-cell-wrap overlap-cell" id="{cell_id}"{_OOB if oob else ""}>',
        f'<form class="name-cell-form" method="post" action="{url}"'
        f' hx-post="{url}" hx-trigger="change" hx-target="#{cell_id}" hx-swap="outerHTML">',
        f'<input type="hidden" name="csrf_token" value="{esc(csrf_token)}">',
        where,
        f'<select name="choice" class="overlap-choice" id="overlap-input-{esc(up.unit.unit_id)}"'
        f' aria-label="What {esc(_original_name(up.unit))} is">{rendered}</select>',
        '<noscript><button type="submit">Save</button></noscript>',
        "</form>",
    ]
    if refused:
        cell.append(f'<p class="name-cell-error" role="alert">{esc(refused)}</p>')
    elif current == "add":
        cell.append(
            f'<p class="name-cell-warning" role="status">The run adds '
            f"{_files(pack.only_in_download + pack.changed)} to “{esc(pack.name)}” "
            "and deletes this download.</p>"
        )
    elif current == "import":
        cell.append('<p class="name-cell-warning" role="status">The run makes this download its own pack.</p>')
        if placed != PLANNED_ROW and becomes_its_own_pack(up):
            library = (
                '<span class="overlap-own-label">Library</span>'
                f"{render_library_cell(up, libraries=libraries, csrf_token=csrf_token)}"
                if library_column(libraries)
                else ""
            )
            cell.append(
                '<div class="overlap-own-pack">'
                '<span class="overlap-own-label">Category</span>'
                f"{render_category_cell(up, csrf_token=csrf_token)}"
                f"{library}"
                '<span class="overlap-own-label">Tags</span>'
                f"{render_tags_cell(up, csrf_token=csrf_token)}"
                "</div>"
            )
    cell.append("</div>")
    return "".join(cell)


DELETION_CELL_ID = "deletion-cell-{unit_id}"
DELETE_NOW_URL = "/admin/import/units/{unit_id}/delete-now"
DELETE_NOW_CONFIRM_URL = "/admin/import/units/{unit_id}/delete-now/confirm"
DELETE_APPROVAL_URL = "/admin/import/units/{unit_id}/delete-approval"


def deletion_cell_id(unit_id: str) -> str:
    return DELETION_CELL_ID.format(unit_id=unit_id)


def beside(unit) -> str:
    """"the picture beside the archive", or however many there are, or "": what a
    deletion takes with the archive, said on the row that does it."""
    images, clips = len(unit.cover_images), len(unit.cover_videos)
    if images + clips == 0:
        return ""
    if images + clips == 1:
        return "the picture beside the archive" if images else "the video beside the archive"
    return f"the {images + clips} pictures and videos beside the archive"


def _and_beside(unit) -> str:
    return f" and {beside(unit)}" if beside(unit) else ""


def pictures_go_first(unit) -> str:
    """What the pop-up says of the pictures beside an archive it asks to
    delete, or ""."""
    if not beside(unit):
        return ""
    if len(unit.cover_images) + len(unit.cover_videos) == 1:
        return f"T{beside(unit)[1:]} goes into the pack first, unless the pack already has that file."
    return f"T{beside(unit)[1:]} go into the pack first, unless the pack already has those files."


def _once_they_are_in_the_pack(unit) -> str:
    """What becomes first of the pictures beside an archive whose deletion
    was approved."""
    if not beside(unit):
        return ""
    one = len(unit.cover_images) + len(unit.cover_videos) == 1
    return f", once {beside(unit)} {'is' if one else 'are'} in the pack"


def render_deletion_cell(up, *, csrf_token: str, state=None, oob: bool = False) -> str:
    """What becomes of a download the library already holds, and what can
    be done about it now - the Action cell of an *Already in library* row.

    `state` is what Delete now has made of it so far (webui/
    held_deletions.py's DeletionState), or None. While it is working the
    cell asks again every two seconds and offers nothing to press; once
    the download is deleted it says so and offers nothing either. Kept, or
    a failure, is said above the row's ordinary offer, so it can be
    pressed again.

    Three kinds of row:

    - CONTAINED (deleted_as_already_held): the run deletes it once every
      file is proven, and Delete now does the same at once.
    - The archive a pack was made from, which nothing can be proven of
      (`same_archive`): a "Delete in the run" box that saves itself on
      change, like every other pre-check cell, and a Delete now that
      opens a pop-up saying nothing was proven, to confirm in.
    - A member of a pack set: kept for its set, and nothing to press.

    And two kinds of *Attention required* row, a file the run never
    deletes, whose button is Delete…, since "now" tells a button from the
    run only where the run deletes too:

    - A lone picture or clip (deletable_picture, asked), under its "Cover
      of…" box: the pop-up shows the picture. What the run does with it is
      the box's to say.
    - An Unrecognized item (deletable_unrecognized), in its Description:
      the pop-up shows its name and size, and a (?) beside the button says
      what else can be done with it."""
    unit_id = up.unit.unit_id
    cell_id = esc(deletion_cell_id(unit_id))
    working = state is not None and state.working
    # It asks for itself every 2 seconds while its deletion works
    # (webui/polling.py).
    poll = polled(deletion_cell_id(unit_id), DELETE_NOW_URL.format(unit_id=unit_id), "2s", when=working)
    wrap = f'<div class="name-cell-wrap deletion-cell" {poll}{_OOB if oob else ""}'
    now_url = esc(DELETE_NOW_URL.format(unit_id=unit_id))
    if working:
        return f'{wrap}><p class="name-cell-warning" role="status">{esc(state.message)}</p></div>'
    if state is not None and state.status == "deleted":
        return f'{wrap}><p class="name-cell-note" role="status">{esc(state.message)}</p></div>'
    cell = [wrap + ">"]
    if state is not None:
        cell.append(f'<p class="name-cell-error" role="alert">{esc(state.message)}</p>')
    token = f'<input type="hidden" name="csrf_token" value="{esc(csrf_token)}">'
    if deletable_picture(up) or deletable_unrecognized(up):
        confirm_url = esc(DELETE_NOW_CONFIRM_URL.format(unit_id=unit_id))
        cell.append(
            f'<a class="button danger" href="{confirm_url}"'
            f' data-fetch-modal="Delete “{esc(up.unit.display_name)}”?">Delete…</a>'
        )
        if deletable_unrecognized(up):
            cell.append(
                " " + _help(f"unrecognized-help-{unit_id}", "About this file", esc(UNRECOGNIZED_HELP))
            )
    elif up.pack_set:
        cell.append(
            f'<p class="name-cell-note">The run keeps this download for the pack set “{esc(up.pack_set)}”.</p>'
        )
    elif deleted_as_already_held(up):
        cell.append(
            f'<p class="name-cell-warning">The run deletes this download{_and_beside(up.unit)} once every '
            "file is confirmed by SHA-256.</p>"
        )
        cell.append(
            f'<form class="deletion-form" method="post" action="{now_url}"'
            f' hx-post="{now_url}" hx-target="#{cell_id}" hx-swap="outerHTML">{token}'
            '<button type="submit" class="danger">Delete now</button></form>'
        )
    elif up.same_archive is not None:
        approval_url = esc(DELETE_APPROVAL_URL.format(unit_id=unit_id))
        checked = " checked" if up.delete_approved else ""
        cell.append(
            f'<form class="name-cell-form" method="post" action="{approval_url}"'
            f' hx-post="{approval_url}" hx-trigger="change" hx-target="#{cell_id}" hx-swap="outerHTML">'
            f'{token}<input type="hidden" name="approved" value="">'
            f'<label class="deletion-approval"><input type="checkbox" name="approved" value="yes"{checked}'
            f' id="delete-approval-{esc(unit_id)}"> Delete in the run</label>'
            '<noscript><button type="submit">Save</button></noscript></form>'
        )
        if up.delete_approved:
            cell.append(
                '<p class="name-cell-warning" role="status">The run deletes this download, as you approved'
                f"{_once_they_are_in_the_pack(up.unit)}.</p>"
            )
        else:
            cell.append(
                f'<p class="name-cell-note">The run keeps this download, because “{esc(up.same_archive.name)}” '
                "does not have every file of it.</p>"
            )
        confirm_url = esc(DELETE_NOW_CONFIRM_URL.format(unit_id=unit_id))
        cell.append(
            f'<a class="button danger" href="{confirm_url}"'
            f' data-fetch-modal="Delete “{esc(up.unit.display_name)}”?">Delete now…</a>'
        )
    cell.append("</div>")
    return "".join(cell)


def render_adding_html(adding, *, editable: bool, csrf_token: str) -> str:
    """The downloads whose new files a run adds to a pack already in the
    library - planned, but becoming no pack, so kept out of the Planned
    tables and their name, category and tags columns. The choice stays
    editable here, so it can be taken back."""
    parts = [
        '<section class="report-section">',
        f"<h4>Adding to packs already in the library ({len(adding)})</h4>",
        '<p class="meta">The run copies only the files a pack lacks, then deletes the download. No file in a pack is '
        "replaced: a file with the same name and other content is added under a name with (2).</p>",
        '<div class="table-scroll"><table class="report-table">',
        "<tr><th>Item</th><th>Into the pack</th>"
        + ("<th>Action</th>" if editable else "")
        + "<th>Note</th></tr>",
    ]
    for up in adding:
        item = f"{_unit_badge(up.unit)} {esc(up.unit.display_name)}"
        into = f"{esc(up.adds_to.name)} <span class=\"meta\">({esc(up.adds_to.category)})</span>"
        action = f"<td>{render_overlap_cell(up, csrf_token=csrf_token)}</td>" if editable else ""
        note = esc(" ".join(up.notes))
        parts.append(f'<tr><td>{item}</td><td>{into}</td>{action}<td class="report-desc">{note}</td></tr>')
    parts.append("</table></div>")
    parts.append("</section>")
    return "\n".join(parts)


def render_no_model_html(units, *, editable: bool, set_cell) -> str:
    """The downloads a run deletes rather than imports, as they hold no model, only pictures,
    documents, videos and programs, and their library deletes packs like that - planned, but
    becoming no pack, so kept out of the Planned tables as the downloads adding to a pack are. What
    each holds is named, file by file, and its picture shown, before anything goes. Its Pack set
    box stays: put in a set, it goes into that set's pack, whose models are in another archive."""
    parts = [
        '<section class="report-section">',
        f"<h4>Holding no model ({len(units)})</h4>",
        '<p class="meta">The run deletes these downloads without importing them, because their library is set to '
        "delete packs without a model. To keep a download that belongs to another download, put both in one "
        "pack set.</p>",
        '<div class="table-scroll"><table class="report-table">',
        "<tr><th>Item</th>"
        + ("<th>Picture</th><th>Pack set</th>" if editable else "")
        + "<th>What it holds</th></tr>",
    ]
    for up in units:
        item = f"{_unit_badge(up.unit)} {esc(up.unit.display_name)}"
        no_model = up.no_model
        shown = ", ".join(no_model.paths)
        more = no_model.files - len(no_model.paths)
        if more > 0:
            shown += f" and {more:,} more"
        library = esc(no_model.library)
        if editable:
            # Its Junk step in Clean up this library: the step has no page
            # of its own.
            library = f'<a href="/admin/libraries/{no_model.library_id}/cleanup?step=junk">{library}</a>'
        holds = (
            f"{esc(no_model.holds[:1].upper() + no_model.holds[1:])}, for “{library}”"
            f'<br><span class="meta">{esc(shown)}</span>'
        )
        picture = _cover_cell(up) if editable else ""
        parts.append(f'<tr><td>{item}</td>{picture}{set_cell(up)}<td class="report-desc">{holds}</td></tr>')
    parts.append("</table></div>")
    parts.append("</section>")
    return "\n".join(parts)


def render_pack_set_cell(
    up,
    *,
    csrf_token: str,
    refused: RefusedName | None = None,
    note: str = "",
    oob: bool = False,
) -> str:
    """One editable Pack set cell - the box that says this archive is one
    of several that make a single pack (planning/pack_sets.py).

    The Renamed cell's twin, deliberately: same self-posting form, same
    `change` trigger, same one-cell swap, same reset button. Two boxes
    side by side that behaved differently would be two things to learn
    for one gesture.

    The one real difference is the `list` attribute. Typing a set name by
    hand for every member is how a set of five becomes a set of four plus
    a typo, and the datalist (rendered once, in the section below) makes
    every member after the first a pick from what is already there.

    `note` is what this unit's set is currently waiting for. It is a
    statement about the set rather than about the box, which is why it is
    passed in rather than derived here - see pack_set_notes.

    `oob` marks the cell as an htmx out-of-band swap, for the one case
    where a request changes a cell it was not sent from: renaming a whole
    set moves every member, and a box still showing the old name would
    put that member back under it the next time it was left."""
    url = esc(PACK_SET_EDIT_URL.format(unit_id=up.unit.unit_id))
    cell_id = esc(pack_set_cell_id(up.unit.unit_id))
    into_the_cell = f' hx-post="{url}" hx-target="#{cell_id}" hx-swap="outerHTML"'
    swap = f' hx-trigger="change, submit" hx-sync="this:replace"{into_the_cell}'
    token = f'<input type="hidden" name="csrf_token" value="{esc(csrf_token)}">'
    rejected = refused if refused is not None and refused.unit_id == up.unit.unit_id else None
    current = up.pack_set
    value = rejected.attempted if rejected is not None else current
    classes = ["name-cell-input"]
    if current:
        classes.append("is-hand-set")
    if rejected is not None:
        classes.append("is-invalid")

    cell = [
        f'<div class="name-cell-wrap" id="{cell_id}"{_OOB if oob else ""}>',
        '<div class="name-cell">',
        f'<form class="name-cell-form" method="post" action="{url}"{swap}>',
        token,
        f'<input type="text" id="pack-set-input-{esc(up.unit.unit_id)}" name="pack_set"'
        f' class="{" ".join(classes)}" value="{esc(value)}"'
        f' list="{PACK_SET_DATALIST_ID}"'
        f' aria-label="Pack set for {esc(_original_name(up.unit))}"'
        f' autocomplete="off" spellcheck="false"'
        f'{' aria-invalid="true"' if rejected is not None else ""}>',
        "</form>",
    ]
    if current:
        cell.append(
            f'<form class="name-cell-form name-cell-reset-form" method="post" action="{url}"'
            f'{into_the_cell}>'
            f'{token}<input type="hidden" name="reset" value="1">'
            '<button type="submit" class="name-cell-reset" title="Take this archive out of its pack set"'
            ' aria-label="Take this archive out of its pack set">&#x21ba;</button></form>'
        )
    cell.append("</div>")
    if rejected is not None:
        cell.append(f'<p class="name-cell-error" role="alert">{esc(rejected.message)}</p>')
    elif note:
        cell.append(f'<p class="name-cell-warning" role="status">{esc(note)}</p>')
    cell.append("</div>")
    return "".join(cell)


def render_category_cell(
    up,
    *,
    csrf_token: str,
    error: str = "",
    attempted: str = "",
    oob: bool = False,
) -> str:
    """One editable Category cell - where this unit's pack will be FILED
    (planning/pack_categories.py). A category is a place, so this changes
    the folder the run creates rather than a label on it.

    A COMBOBOX WITH FREE TEXT: the <datalist> offers every category the
    library already holds, and typing a new one is still one keystroke
    away - on a fresh install the list is empty and the first few are
    typed, which is fine.

    `_UNSORTED` IS THE PLACEHOLDER, NOT THE VALUE, and that is a
    deliberate reading of "pre-filled with _UNSORTED". A browser filters
    a datalist's suggestions by the text already in its box, so a box
    whose VALUE was `_UNSORTED` would offer `_UNSORTED` and nothing else
    until somebody cleared it - the one thing a combobox must not do. As
    a placeholder it reads exactly the same on an untouched row, and the
    whole list opens under it. An empty box is `_UNSORTED` on the server
    (pack_categories.is_default), so leaving it blank is choosing the
    default, as it is in the Pack name box.

    A chosen category is a real value and is tinted, the way a hand-set
    name is, so the rows somebody has decided about stand out from the
    ones nobody has.

    NOT OFFERED ON A MEMBER OF A SET THAT MERGES. Several archives
    becoming one pack are filed as one, by the box on the set's own row
    (render_pack_set_category_cell). A box here would take a choice and
    then not honour it, so the cell says where the choice is made
    instead. The operator's earlier choice is not thrown away: it is
    still in the file, and it applies again if the archive leaves the
    set. A set of ONE archive and its cover merges nothing - the archive
    builds its own pack - so its box stays.

    `oob` is for the Pack set box, which changes whether a row's set
    merges and so which of the two this cell should be.
    """
    cell_id = esc(category_cell_id(up.unit.unit_id))
    wrap = f'<div class="name-cell-wrap category-cell" id="{cell_id}"{_OOB if oob else ""}>'
    if up.destination is None:
        # A pack set's cover: it becomes no pack, so it is filed wherever
        # the pack it goes into is. A box here would take a choice that
        # nothing would ever read.
        return (
            f'{wrap}<span class="category-with-set" title="A cover goes into the pack its set makes, '
            f'and is filed with it">with its pack</span></div>'
        )
    if up.pack_set and up.set_merges:
        return f"{wrap}{_WITH_ITS_PACK_SET}</div>"
    if not becomes_its_own_pack(up):
        # Drawn only after an overlap choice on a planned row turned it
        # into something else: adding its files to a pack, or waiting for
        # a choice. Neither is a pack of its own to file.
        return f"{wrap}{_not_its_own_pack(up)}</div>"
    url = esc(CATEGORY_EDIT_URL.format(unit_id=up.unit.unit_id))
    current = up.destination.category if up.destination else UNSORTED_CATEGORY_NAME
    chosen = current != UNSORTED_CATEGORY_NAME
    value = attempted if error else (current if chosen else "")
    classes = ["name-cell-input"]
    if chosen and not error:
        classes.append("is-chosen")
    if error:
        classes.append("is-invalid")
    cell = [
        wrap,
        '<div class="name-cell">',
        f'<form class="name-cell-form" method="post" action="{url}"'
        f' hx-post="{url}" hx-target="#{cell_id}" hx-swap="outerHTML"'
        ' hx-trigger="change, submit" hx-sync="this:replace">',
        f'<input type="hidden" name="csrf_token" value="{esc(csrf_token)}">',
        f'<input type="text" name="category" class="{" ".join(classes)}" value="{esc(value)}"'
        f' placeholder="{UNSORTED_CATEGORY_NAME}" list="{CATEGORY_DATALIST_ID}"'
        f' aria-label="Category for {esc(_original_name(up.unit))}"'
        ' autocomplete="off" spellcheck="false"'
        f'{' aria-invalid="true"' if error else ""}>',
        "</form>",
        "</div>",
    ]
    if error:
        cell.append(f'<p class="name-cell-error" role="alert">{esc(error)}</p>')
    elif up.category_note:
        cell.append(_category_note(up.category_note))
    cell.append("</div>")
    return "".join(cell)


def _category_note(note: str) -> str:
    """Why this row's category is empty again: the one chosen was
    renamed. Gone once one is chosen."""
    return f'<p class="name-cell-warning" role="status">{esc(note)}</p>'


def _not_its_own_pack(up) -> str:
    """What a planned row's Category and Tags cells say once its overlap
    choice stopped it being a pack of its own."""
    if up.adds_to is not None:
        return (
            f'<span class="category-with-set" title="Its new files go into a pack already in the library">'
            f"into &ldquo;{esc(up.adds_to.name)}&rdquo;</span>"
        )
    return '<span class="category-with-set">once it is imported</span>'


#: What the Packs heading's (?) says.
_PACKS_HELP = (
    "Type a name to change the name of the pack. An empty box brings the proposed name back. When another "
    "pack already has the name, the box is marked, and the run skips the download."
)

#: What the Pack sets heading's (?) says.
_PACK_SETS_HELP = (
    "Give two or more downloads the same name in the <strong>Pack set</strong> column, and the run makes one "
    "pack with a folder for each download. A model file without an archive goes in the pack itself, beside "
    "the folders. A set is made whole or not at all: while one download is not ready, the run leaves all "
    "of them alone."
)


def _help(help_id: str, label: str, text: str) -> str:
    """A (?) beside what it explains, its text shown while the pointer
    rests on it or it has the focus: _macros.html's help, for the
    sections built here rather than in a template. `text` is already
    escaped HTML, phrasing content only, since the mark sits in a
    heading."""
    return (
        '<span class="help">'
        f'<button type="button" class="help-mark" aria-label="{esc(label)}" '
        f'aria-describedby="{help_id}">?</button>'
        f'<span class="help-text" id="{help_id}" role="tooltip">{text}</span>'
        "</span>"
    )


def _cell_denied(sentence: str) -> str:
    """The denied icon in a cell whose choice is made elsewhere, saying
    where on hover and to a screen reader: the same drawing as the
    _macros.html denied_icon, in the muted colour. `sentence` is already
    escaped."""
    return (
        f'<span class="denied set-cell-denied" role="img" aria-label="{sentence}" title="{sentence}">'
        '<svg viewBox="0 0 24 24" focusable="false"><circle cx="12" cy="12" r="9"/>'
        '<path d="M5.64 5.64l12.72 12.72"/></svg></span>'
    )


#: What an archive's Category, Library, Tech and Tags cells show once its
#: set merges: the pack it becomes part of is filed and tagged on the
#: set's own row. The denied icon, saying so on hover: the words would be
#: one phrase four times over on every member's row.
_WITH_ITS_PACK_SET = _cell_denied("with its pack set")


#: Where a planned unit's library is posted (planning/pack_libraries.py),
#: the cell it comes back into, and where a whole set's is posted - the
#: Library column.
LIBRARY_EDIT_URL = "/admin/import/units/{unit_id}/library"
LIBRARY_CELL_ID = "library-cell-{unit_id}"
PACK_SET_LIBRARY_URL = "/admin/import/pack-sets/library"


def library_cell_id(unit_id: str) -> str:
    return LIBRARY_CELL_ID.format(unit_id=unit_id)


def pack_set_library_cell_id(name: str) -> str:
    return f"pack-set-library-{pack_set_key(name)}"


def _library_select(place, libraries, *, label: str) -> str:
    """The libraries a new pack can go to, with the one it goes to
    selected. One chosen earlier that cannot be written now is shown, so
    the row says what was chosen, and cannot be picked again."""
    options = []
    if place.refusal:
        known = libraries.option(place.id)
        why = known.state if known is not None and known.state else "cannot be written"
        options.append(f'<option value="{place.id}" selected disabled>{esc(place.label)} ({esc(why)})</option>')
    for option in libraries.offered:
        selected = " selected" if option.id == place.id and not place.refusal else ""
        options.append(f'<option value="{option.id}"{selected}>{esc(option.label)}</option>')
    classes = "library-choice is-chosen" if place.chosen and not place.refusal else "library-choice"
    return f'<select name="library" class="{classes}" aria-label="{esc(label)}">{"".join(options)}</select>'


def _library_form(url: str, cell_id: str, csrf_token: str, select: str, hidden: str = "") -> str:
    """A select that saves itself on change, like every other pre-check
    cell; with JavaScript off, the button under <noscript> posts it."""
    return (
        f'<form class="name-cell-form" method="post" action="{url}"'
        f' hx-post="{url}" hx-trigger="change" hx-target="#{cell_id}" hx-swap="outerHTML"'
        ' hx-sync="this:replace">'
        f'<input type="hidden" name="csrf_token" value="{esc(csrf_token)}">{hidden}{select}'
        '<noscript><button type="submit">Save</button></noscript></form>'
    )


def render_library_cell(
    up,
    *,
    libraries,
    csrf_token: str,
    status: str = "",
    oob: bool = False,
) -> str:
    """One editable Library cell - which library the pack is filed in
    (planning/library_choice.py has the rule, planning/pack_libraries.py
    keeps a choice). Beside Category, and drawn the way Category is,
    because the category says which library is selected until another is
    chosen.

    Always a select of the libraries that can be written: the library
    holding the category selected when only one writable library does,
    the default otherwise, with a line saying where the category already
    is when that is why.

    On a row held because the library chosen for it cannot be written
    (LIBRARY_NOT_WRITABLE) it is in the Action cell of Attention
    required, so the hold can be answered where it is said.
    """
    cell_id = esc(library_cell_id(up.unit.unit_id))
    wrap = f'<div class="name-cell-wrap library-cell" id="{cell_id}"{_OOB if oob else ""}>'
    if up.destination is None:
        return (
            f'{wrap}<span class="category-with-set" title="A cover goes into the pack its set makes, '
            f'and is filed with it">with its pack</span></div>'
        )
    if up.pack_set and up.set_merges:
        return f"{wrap}{_WITH_ITS_PACK_SET}</div>"
    held = NeedsAttentionReason.LIBRARY_NOT_WRITABLE in up.needs_attention_reasons
    if not becomes_its_own_pack(up) and not held:
        return f"{wrap}{_not_its_own_pack(up)}</div>"
    place = up.library
    if place is None or libraries is None:
        return f"{wrap}</div>"
    url = esc(LIBRARY_EDIT_URL.format(unit_id=up.unit.unit_id))
    select = _library_select(place, libraries, label=f"Library for {_original_name(up.unit)}")
    cell = [wrap, _library_form(url, cell_id, csrf_token, select)]
    if status:
        cell.append(f'<p class="name-cell-note" role="status">{esc(status)}</p>')
    if place.note:
        cell.append(f'<p class="name-cell-note">{esc(place.note)}</p>')
    cell.append(_thumbnails_held_note(place))
    cell.append("</div>")
    return "".join(cell)


def _thumbnails_held_note(place) -> str:
    """The line under a Library cell whose library holds its thumbnails:
    a pack filed there gets none yet, and the page must say so."""
    if not getattr(place, "thumbnails_held", False):
        return ""
    return f'<p class="name-cell-note">The thumbnails of {esc(place.label)} are paused: this pack waits for them.</p>'


def held_libraries_of(planned) -> list[str]:
    """The libraries planned packs go to whose thumbnails are held, by
    name, in the order first met."""
    names: dict[str, None] = {}
    for up in planned:
        place = up.library
        if place is not None and place.thumbnails_held:
            names[place.label] = None
    return list(names)


def render_pack_set_library_cell(plan: PackSetPlan, *, libraries, csrf_token: str, oob: bool = False) -> str:
    """The library the pack a set makes is built in, chosen on the set's
    row like its category - a set that merges is one pack, and its
    archives are extracted into the library it is built in."""
    cell_id = esc(pack_set_library_cell_id(plan.name))
    wrap = f'<div class="name-cell-wrap library-cell" id="{cell_id}"{_OOB if oob else ""}>'
    place = plan.library
    if not plan.merges or place is None or libraries is None:
        return f"{wrap}{_ON_THE_ARCHIVES_ROW if plan.archive_count == 1 else ''}</div>"
    url = esc(PACK_SET_LIBRARY_URL)
    select = _library_select(place, libraries, label=f"Library for the pack set {plan.name}")
    hidden = f'<input type="hidden" name="set_name" value="{esc(plan.name)}">'
    cell = [wrap, _library_form(url, cell_id, csrf_token, select, hidden)]
    if place.note:
        cell.append(f'<p class="name-cell-note">{esc(place.note)}</p>')
    cell.append(_thumbnails_held_note(place))
    cell.append("</div>")
    return "".join(cell)


def _library_w(libraries, shown: bool, held=()) -> str:
    """The Library column's whole width, zero when it is not there: the
    longest label at 0.58em a character, the cell's 1.2rem of padding and
    1.8rem for the select's own arrow."""
    return f"calc({_library_ch(libraries, held)} * 0.58em + 3rem)" if shown else "0rem"


def library_column(libraries) -> bool:
    """Whether the pre-check has a Library column: only with two or more
    libraries that can be written (planning/library_choice.py). With one
    the page is as it was before there could be several."""
    return libraries is not None and libraries.several


#: Where a planned unit's print technology is posted
#: (planning/pack_technologies.py), the cell it comes back into, and
#: where a whole set's is posted - the Tech column.
TECHNOLOGY_EDIT_URL = "/admin/import/units/{unit_id}/technology"
TECHNOLOGY_CELL_ID = "technology-cell-{unit_id}"
PACK_SET_TECHNOLOGY_URL = "/admin/import/pack-sets/technology"

#: The tooltip on a Resin nobody chose: it came from the download's files
#: (planning/dryrun.found_technology_of).
_FOUND_RESIN_TITLE = (
    "Resin because of its files: a resin slicer&rsquo;s project, "
    "or &ldquo;supported&rdquo; in a file or folder name"
)


def technology_cell_id(unit_id: str) -> str:
    return TECHNOLOGY_CELL_ID.format(unit_id=unit_id)


def pack_set_technology_cell_id(name: str) -> str:
    return f"pack-set-technology-{pack_set_key(name)}"


def _technology_select(technology: str | None, found: str | None, *, label: str) -> str:
    """None, Resin or FDM, the one in force selected. Tinted where it
    differs from what the files say, as every chosen cell is; a Resin
    that came from the files says so on hover."""
    current = pack_technologies.as_choice(technology)
    chosen = current != pack_technologies.as_choice(found)
    options = "".join(
        f'<option value="{value}"{" selected" if value == current else ""}>{text}</option>'
        for value, text in pack_technologies.LABELS.items()
    )
    # The Library cell's look, which is the select beside it.
    classes = "library-choice technology-choice is-chosen" if chosen else "library-choice technology-choice"
    title = f' title="{_FOUND_RESIN_TITLE}"' if not chosen and current == "resin" else ""
    return f'<select name="technology" class="{classes}" aria-label="{esc(label)}"{title}>{options}</select>'


def render_technology_cell(up, *, csrf_token: str, oob: bool = False) -> str:
    """One editable Tech cell - the print technology this unit's pack
    gets. It starts on what the download's files say, and the pack gets
    what it shows. On the rows that have a Category cell, and saying the
    same thing where they do not: a cover goes with its pack, a member
    of a set that merges with its set, and a download adding its files
    to a pack is no pack."""
    cell_id = esc(technology_cell_id(up.unit.unit_id))
    wrap = f'<div class="name-cell-wrap technology-cell" id="{cell_id}"{_OOB if oob else ""}>'
    if up.destination is None:
        return (
            f'{wrap}<span class="category-with-set" title="A cover goes into the pack its set makes">'
            "with its pack</span></div>"
        )
    if up.pack_set and up.set_merges:
        return f"{wrap}{_WITH_ITS_PACK_SET}</div>"
    if not becomes_its_own_pack(up):
        return f"{wrap}{_not_its_own_pack(up)}</div>"
    url = esc(TECHNOLOGY_EDIT_URL.format(unit_id=up.unit.unit_id))
    select = _technology_select(
        up.technology, up.found_technology, label=f"Print technology for {_original_name(up.unit)}"
    )
    return f"{wrap}{_library_form(url, cell_id, csrf_token, select)}</div>"


def render_pack_set_technology_cell(plan: PackSetPlan, *, csrf_token: str, oob: bool = False) -> str:
    """The print technology of the pack a set makes, chosen on the set's
    row like its category: it starts on Resin when any of its archives'
    files say so."""
    cell_id = esc(pack_set_technology_cell_id(plan.name))
    wrap = f'<div class="name-cell-wrap technology-cell" id="{cell_id}"{_OOB if oob else ""}>'
    if not plan.merges:
        return f"{wrap}{_ON_THE_ARCHIVES_ROW if plan.archive_count == 1 else ''}</div>"
    select = _technology_select(
        plan.technology, plan.found_technology, label=f"Print technology for the pack set {plan.name}"
    )
    hidden = f'<input type="hidden" name="set_name" value="{esc(plan.name)}">'
    return f"{wrap}{_library_form(esc(PACK_SET_TECHNOLOGY_URL), cell_id, csrf_token, select, hidden)}</div>"


def _held_for_its_library(plan: PackSetPlan) -> bool:
    """A set that merges, held because the library chosen for it cannot
    be written now: its row is where another is chosen."""
    return plan.merges and plan.library is not None and bool(plan.library.refusal)


def _library_ch(libraries, held=()) -> int:
    """The Library column's width in characters: its longest label, or a
    held set's "label (read-only)", which its select shows too."""
    names = [option.label for option in libraries.offered]
    for place in held:
        known = libraries.option(place.id)
        names.append(f"{place.label} ({known.state if known is not None else ''})")
    return max([8, *(len(name) for name in names)])


def render_tags_cell(
    up,
    *,
    csrf_token: str,
    error: str = "",
    oob: bool = False,
) -> str:
    """One editable Tags cell - the chips this unit will carry into the
    library, and the box that adds another (planning/pack_tags.py).

    WHY IT IS HERE AND NOT ONLY ON THE PACK PAGE. A tag is the one thing
    about a pack that disk cannot re-derive and nobody else will supply,
    and the machinery to attach one has existed - it is simply never used,
    because it asks for a second visit to a second page about a pack whose
    contents the operator last saw when it was an archive. This is the row
    where they were looking at the thing.

    THE SIMPLEST EDITABLE CELL ON THIS PAGE, and deliberately so. A name
    can collide, so the Renamed box carries a warning line and re-asks
    the filesystem; a pack set is a statement about the rows around it,
    so editing one swaps its neighbours out of band. A tag is a fact
    about one unit: nothing else on the page changes meaning, so this
    cell answers with itself and nothing more.

    CHIPS, AND A BOX THAT TAKES SEVERAL. What is stored is shown as chips,
    each its own small form, which is what lets one be removed without
    re-submitting the others. What is TYPED is split on commas
    (library_db.split_typed_tags) - except text that is a whole existing
    name, because category names may carry commas ("Vases, Pots, Planters,
    Bowls, Boxes", "Chalices, Goblets, Glasses") and a tag borrowed from
    one must not come apart.

    THE BOX IS NEVER REPLACED. Its forms post through base.html's tag
    handler, which empties the box at submit and swaps only the chips, so
    tags can be typed one Enter after another at full speed.

    It reuses `.tag-chip` from the pack page, minus that page's three
    controls: there is no viewer to hide a tag from and no authorship to
    protect, because nothing here is shared with anybody yet - this is
    one operator editing a plan.
    """
    url = esc(TAGS_ADD_URL.format(unit_id=up.unit.unit_id))
    remove_url = esc(TAGS_REMOVE_URL.format(unit_id=up.unit.unit_id))
    cell_id = esc(tags_cell_id(up.unit.unit_id))
    if up.destination is None:
        # A pack set's cover becomes no pack, so it has no tags of its own
        # - a tag typed here was stored against the picture and applied
        # to nothing. The pack's tags are on the archive's row.
        return f'<div class="tags-cell" id="{cell_id}"{_OOB if oob else ""}></div>'
    if up.pack_set and up.set_merges:
        # One pack out of several archives has one list of tags, and it
        # is on the set's own row (render_pack_set_tags_cell). The note
        # sits inside the chips element on purpose: a tag posted from a
        # page drawn before the archive joined the set is answered with
        # this cell, and base.html's queue swaps only the chips - so the
        # note replaces them rather than the chips simply vanishing.
        return (
            f'<div class="tags-cell" id="{cell_id}"{_OOB if oob else ""}>'
            f'<div class="tag-chips" id="{esc(tag_chips_id(up.unit.unit_id))}">{_WITH_ITS_PACK_SET}</div></div>'
        )
    if not becomes_its_own_pack(up):
        # See render_category_cell. Inside the chips element for the same
        # reason the pack set's note is: a stale post swaps the chips.
        return (
            f'<div class="tags-cell" id="{cell_id}"{_OOB if oob else ""}>'
            f'<div class="tag-chips" id="{esc(tag_chips_id(up.unit.unit_id))}">{_not_its_own_pack(up)}</div></div>'
        )
    # Every form here posts through base.html's tag handler, named by
    # `data-tag-target`: the chips and the error line are the only thing a
    # response replaces, and the box is never swapped - so the cursor stays
    # in it and a fast typist's next letter is not thrown away with it.
    # With JavaScript off each is still a plain form.
    chips_id = esc(tag_chips_id(up.unit.unit_id))
    through_the_queue = f' data-tag-target="{chips_id}"'
    token = f'<input type="hidden" name="csrf_token" value="{esc(csrf_token)}">'
    label = esc(_original_name(up.unit))

    cell = [f'<div class="tags-cell" id="{cell_id}"{_OOB if oob else ""}>', f'<div class="tag-chips" id="{chips_id}">']
    for tag in up.tags:
        cell.append(
            f'<span class="tag-chip">{esc(tag)}'
            f'<form method="post" action="{remove_url}"{through_the_queue}>'
            f'{token}<input type="hidden" name="name" value="{esc(tag)}">'
            f'<button type="submit" class="tag-drop" title="Take this tag off {label}"'
            f' aria-label="Take the tag {esc(tag)} off {label}">&times;</button>'
            "</form></span>"
        )
    if error:
        cell.append(f'<p class="name-cell-error" role="alert">{esc(error)}</p>')
    cell.append("</div>")
    cell.append(
        f'<form class="tag-add" method="post" action="{url}"{through_the_queue}>'
        f"{token}"
        # No `maxlength`: a comma between names adds several at once
        # (library_db.split_typed_tags), and each is measured on its own.
        f'<input type="text" id="{esc(tag_input_id(up.unit.unit_id))}" name="name" list="{TAGS_DATALIST_ID}"'
        f' placeholder="Add tags" title="A comma between names adds several at once"'
        f' aria-label="Add tags to {label}" autocomplete="off" spellcheck="false">'
        "</form>"
    )
    cell.append("</div>")
    return "".join(cell)


#: How many blockers are worth naming before the count is the only
#: useful part, in a row's Description. Two, so a set of twenty does not
#: fill the row; the sets section names them all.
_MAX_NAMED_BLOCKERS = 2


def pack_set_hold_sentences(plan: PackSetPlan, unit_id: str, *, cap: int | None = _MAX_NAMED_BLOCKERS) -> str:
    """Why this set is held, said from the point of view of ONE member,
    in one sentence for each reason. `unit_id` "" says it from no
    member's point of view.

    Per member, because a statement about the SET pasted under every
    member made the member that WAS the blocker read "waiting for" its
    own filename (reported, against four real downloads). A blocker is
    named with its reason, since "Waiting for Doom Shaper TDAR.jpg"
    gives nothing to act on. A file that can never be in a set is not
    waited for, and one held for a name needs that name. A set can be
    short of packs AND blocked at once, so every sentence that is true
    is said, not the first.

    `cap` names that many other blockers and counts the rest; None names
    them all, where the sets section has room.
    """
    mine = next((b for b in plan.blocked_by if b.unit_id == unit_id), None)
    others = [b for b in plan.blocked_by if b.unit_id != unit_id]
    said: list[str] = []
    if mine is not None:
        if mine.permanent:
            said.append(f"This file cannot be in a pack set: {mine.why}.")
        elif mine.needs_a_name:
            said.append("Give this download another name, and the set can go ahead.")
        else:
            said.append(f"The set is waiting for this download: {mine.why}.")
    shown = others if cap is None else others[:cap]
    for blocker in shown:
        if blocker.permanent:
            said.append(f"{blocker.display_name} cannot be in a pack set: {blocker.why}.")
        elif blocker.needs_a_name:
            # Not waiting: nothing happens until that download is
            # renamed.
            said.append(f"{blocker.display_name} needs another name.")
        else:
            said.append(f"Waiting for {blocker.display_name}: {blocker.why}.")
    if len(others) > len(shown):
        said.append(f"And {len(others) - len(shown)} more.")
    if plan.lone:
        said.append("A pack set must contain at least two packs.")
    if plan.cover_unit_ids and not plan.archive_count:
        if unit_id in plan.cover_unit_ids:
            said.append("This picture has no pack in the set to join.")
        else:
            said.append("There is no pack in this set for its picture to join.")
    return " ".join(said)


def pack_set_state(plan: PackSetPlan) -> str:
    """Why the set is held, from no member's point of view - for the
    places that describe the set itself rather than a row in it: the
    sets section, the pipeline panel, the text report."""
    return pack_set_hold_sentences(plan, "", cap=None)


def pack_set_notes(report: DryRunReport) -> dict[str, str]:
    """unit_id -> the short line under its Pack set box: what is already
    spoken for about the folder a ready set is heading for.

    A held set's line went: its members are under Attention required,
    whose Description says why (pack_set_hold_sentences), and the box
    names the set."""
    notes: dict[str, str] = {}
    for plan in report.pack_sets:
        if plan.ready and plan.warning:
            for unit_id in plan.member_unit_ids:
                notes[unit_id] = plan.warning
    return notes


def _pack_set_cell(up, *, editable: bool, csrf_token: str, refused: RefusedName | None, note: str) -> str:
    """The Pack set column, on every unit table rather than only the
    planned ones.

    That breadth is required by the hold rule, not decoration: a set is
    only built when every member is ready, so the member that is still
    downloading has to be joinable BEFORE it is - or the set can never be
    set up in advance, which is the one moment the operator is looking at
    all the archives at once."""
    if not editable:
        return esc(up.pack_set)
    return render_pack_set_cell(up, csrf_token=csrf_token, refused=refused, note=note)


def render_pack_sets_html(
    report: DryRunReport,
    *,
    editable: bool = False,
    csrf_token: str = "",
    rename_error: str = "",
    oob: bool = False,
) -> str:
    """The "Pack sets" section: what each set will become, out of what,
    and whether the run can build it.

    Always emitted, even with nothing in it, because it carries the one
    <datalist> every Pack set box points at and it is the target an edit
    swaps out of band. An empty batch renders an empty container and no
    heading, so a report nobody has grouped anything in looks exactly as
    it always did.

    THE LAST SECTION ON THE PAGE, inside the Planned tables' scroll box.
    Above them, the first archive given a set name would put the section
    in over the rows being worked on, and every archive added after it
    would push them further down. Below them, it grows where nothing is
    read yet.

    ON THE PLANNED TABLES' GRID, column for column: a set's row is a
    pack's row, so it has the same twelve cells in the same places - the
    stacked boxes where an archive's crate is, the picture the pack will
    have, the list of what it is made of behind the file icon, the name
    box at the same x and the same width, and the sizes summed. Its Pack
    set and Notes cells are the denied icon: a set does not join a set,
    and its notes are its state, said under its name. The scroll box's
    custom properties are its widths too (_planned_grid), so the two
    cannot disagree about a column."""
    parts = [f'<div id="{PACK_SETS_ELEMENT_ID}"{_OOB if oob else ""}>']
    options = "".join(f'<option value="{esc(plan.name)}"></option>' for plan in report.pack_sets)
    parts.append(f'<datalist id="{PACK_SET_DATALIST_ID}">{options}</datalist>')
    if not report.pack_sets:
        parts.append("</div>")
        return "\n".join(parts)

    by_unit = {up.unit.unit_id: up for up in report.unit_plans}
    parts.append('<section class="report-section">')
    # The how-it-works behind a (?) beside the heading, where it was a
    # paragraph under it: read once, it was five lines between the
    # heading and the rows on every pre-check.
    sets_help = _help("pack-sets-help", "About pack sets", _PACK_SETS_HELP) if editable else ""
    parts.append(f"<h4>Pack sets ({len(report.pack_sets)}){sets_help}</h4>")
    if rename_error:
        parts.append(f'<p class="name-cell-error" role="alert">{esc(rename_error)}</p>')
    with_library, _style = _planned_grid(report, editable=editable)
    libraries = report.libraries
    parts.append('<table class="report-table report-table-pack-sets report-grid">')
    parts.append(_planned_colgroup(editable=editable, with_library=with_library))
    parts.append(_planned_heading(editable=editable, with_library=with_library, name="Pack set name"))
    for plan in report.pack_sets:
        members = []
        ups = []
        covers = files = 0
        covering = set(plan.cover_unit_ids)
        rooted = set(plan.root_unit_ids) if plan.merges else set()
        for unit_id in plan.member_unit_ids:
            up = by_unit.get(unit_id)
            if up is None:
                continue
            ups.append(up)
            if unit_id in covering:
                # A cover becomes the pack's picture, never a folder in it
                # - which is what "→ name/" said of a .jpg.
                members.append(f"{esc(_original_name(up.unit))} &rarr; the pack&rsquo;s cover")
                covers += 1
                continue
            if unit_id in rooted:
                # A model file that came without an archive goes in the
                # pack itself.
                members.append(f"{esc(_original_name(up.unit))} &rarr; the pack&rsquo;s root")
                files += len(up.unit.sources)
                continue
            folder = up.destination.stl_tmp_folder_name if up.destination else up.unit.display_name
            members.append(f"{esc(_original_name(up.unit))} &rarr; {esc(folder)}/")
        editable_cells = ""
        if editable:
            library = (
                '<td class="library-col">'
                f"{render_pack_set_library_cell(plan, libraries=libraries, csrf_token=csrf_token)}</td>"
                if with_library
                else ""
            )
            editable_cells = (
                f'<td class="category-col">{render_pack_set_category_cell(plan, csrf_token=csrf_token)}</td>'
                f"{library}"
                f'<td class="technology-col">{render_pack_set_technology_cell(plan, csrf_token=csrf_token)}</td>'
                f'<td class="tags-col">{render_pack_set_tags_cell(plan, csrf_token=csrf_token)}</td>'
                f'<td class="pack-set-col">{_ITSELF_THE_PACK_SET}</td>'
            )
        cover = _pack_set_cover_cell(plan, ups) if editable else ""
        actual_size, est_size = _pack_set_sizes(ups, covering)
        counts = _pack_set_counts(len(members), covers, files=files, roots=len(rooted))
        parts.append(
            f"<tr>{_pack_set_type_cell(len(members), counts)}{cover}{_pack_set_file_cell(members)}"
            f'<td class="renamed-col">{_pack_set_name_cell(plan, editable=editable, csrf_token=csrf_token)}'
            f"{render_pack_set_state(plan)}</td>"
            f"{editable_cells}"
            f'<td>{actual_size}</td><td>{est_size}</td><td class="notes-col">{_NO_NOTES_FOR_A_SET}</td></tr>'
        )
    parts.append("</table>")
    parts.append("</section>")
    parts.append("</div>")
    return "\n".join(parts)


#: A set's Pack set and Notes cells: the denied icon in the muted
#: colour, as on its archives' rows - the row IS the set, and what it
#: would have as a note is its state, under its name.
_ITSELF_THE_PACK_SET = _cell_denied("this row is the pack set")
_NO_NOTES_FOR_A_SET = _cell_denied("no notes for a pack set")


def _pack_set_counts(members: int, covers: int, *, files: int = 0, roots: int = 0) -> str:
    """What a set is made of, counted: "1 pack, 1 file". A cover is
    counted apart, since it becomes the pack's picture, not a pack in it,
    and so are the `files` of the `roots` members whose files go in the
    pack itself."""
    packs = members - covers - roots
    counts = []
    if packs:
        counts.append("1 pack" if packs == 1 else f"{packs} packs")
    if files:
        counts.append("1 file" if files == 1 else f"{files} files")
    if covers:
        counts.append("1 cover" if covers == 1 else f"{covers} covers")
    return ", ".join(counts)


def _pack_set_type_cell(members: int, counts: str) -> str:
    """A set's first cell: stacked boxes where an archive's row has its
    crate, with how many downloads make it up where the crate has its
    volume count, and what they are on hover."""
    title = f"Pack set: {counts}" if counts else "Pack set"
    return (
        f'<td class="type-col"><span class="type-icon is-pack-set" title="{title}">{_STACK_SVG}'
        f'<span class="type-count">{members}</span></span></td>'
    )


def _pack_set_file_cell(members: list[str]) -> str:
    """What each download in the set becomes, behind the file icon a
    planned row keeps its filename behind, one line each. It was a "2
    packs" button in a column of its own that opened the list. `members`
    is already escaped."""
    if not members:
        return '<td class="file-col"></td>'
    return (
        f'<td class="file-col"><span class="file-icon" title="{"&#10;".join(members)}" '
        f'aria-label="What the pack is made of: {"; ".join(members)}" tabindex="0">{_FILE_SVG}</span></td>'
    )


def _pack_set_cover_cell(plan: PackSetPlan, ups) -> str:
    """The picture the set's pack will have: its cover, when a picture
    was put in the set as one, which the run makes the pack's cover after
    the merge; else the first picture that arrived with one of its
    downloads, in the set's own order - the one the Cover cell of that
    download's row shows. With several to choose from the pack's cover
    rules decide once it exists, as they do for one archive with two
    pictures beside it."""
    covering = set(plan.cover_unit_ids)
    chosen = next((up for up in ups if up.unit.unit_id in covering and picture_of(up) is not None), None)
    if chosen is None:
        chosen = next((up for up in ups if picture_of(up) is not None), None)
    if chosen is None:
        return '<td class="cover-cell"><div class="no-thumb" title="No picture arrived with this set"></div></td>'
    return _cover_cell(chosen)


def _pack_set_sizes(ups, covering: set[str]) -> tuple[str, str]:
    """A set's Actual size and Estimated unpacked size: its downloads'
    summed. A cover is a picture copied as it is, so its bytes count once
    in each. A member the scan could not estimate - one held for
    something, as a set's members are while it waits - still has its size
    on disk, but nothing says what it unpacks to, so the estimate is left
    empty rather than given short; one that is a guess (`is_exact` false)
    makes the sum a guess, marked as on a planned row."""
    actual = estimated = 0
    exact = True
    unknown = False
    for up in ups:
        if up.space_estimate is not None:
            actual += up.space_estimate.compressed_size_bytes
            estimated += up.space_estimate.estimated_extracted_bytes
            exact = exact and up.space_estimate.is_exact
        elif up.unit.unit_id in covering:
            actual += up.unit.total_size_bytes
            estimated += up.unit.total_size_bytes
        else:
            actual += up.unit.total_size_bytes
            unknown = True
    if not ups:
        return "", ""
    if unknown:
        return format_size(actual), ""
    est = format_size(estimated)
    return format_size(actual), est if exact else f"~{est}"


def render_pack_set_state(plan: PackSetPlan, *, oob: bool = False) -> str:
    """One set's state: ready or held, and the warning under it, under
    its name box - the Planned tables have no State column and a set's
    row is on their grid, so it is said where a planned row says what is
    wrong with its name. Its own element because choosing the set's
    category can make a warning appear or clear - the folder it names is
    `<category>/<set>` - and the category box answers with this out of
    band rather than redrawing the row it sits in."""
    if plan.ready:
        state = '<span class="pack-set-ready">Ready: the run will build this pack</span>'
    else:
        state = f"Held: {esc(pack_set_state(plan))}"
    if plan.warning:
        state += f'<br><span class="pack-set-warning">{esc(plan.warning)}</span>'
    return (
        f'<div class="pack-set-state" id="{esc(pack_set_state_id(plan.name))}"{_OOB if oob else ""}>'
        f"{state}</div>"
    )


#: What the set's Category, Library, Tech and Tags cells show for a set of
#: ONE archive and its cover: nothing is merged, so the pack is the one
#: that archive makes, filed and tagged by the boxes on its own row. The
#: denied icon, saying so on hover: the words in all four cells would be
#: one phrase four times over, and in columns that narrow they would run
#: into each other.
_ON_THE_ARCHIVES_ROW = _cell_denied("on the archive&rsquo;s row")


def render_pack_set_category_cell(
    plan: PackSetPlan,
    *,
    csrf_token: str,
    error: str = "",
    attempted: str = "",
    oob: bool = False,
) -> str:
    """The category of the pack a set makes - chosen here, once, rather than on
    its archives' rows.

    A set that merges is one pack, one pack is one folder, and so it has
    exactly one category - which belongs to none of its archives. Each of
    their rows says "with its pack set" and points here. The box is the
    one the Planned tables use: the same datalist, `_UNSORTED` as the
    placeholder rather than the value, and a chosen category tinted.

    Offered on a HELD set as well as a ready one, for the reason the Pack
    set box is on the needs-attention tables: a set is arranged before
    its last archive has arrived, and the choice waits in pack_sets.json
    until it has."""
    cell_id = esc(pack_set_category_cell_id(plan.name))
    wrap = f'<div class="name-cell-wrap category-cell" id="{cell_id}"{_OOB if oob else ""}>'
    if not plan.merges:
        return f"{wrap}{_ON_THE_ARCHIVES_ROW if plan.archive_count == 1 else ''}</div>"
    url = esc(PACK_SET_CATEGORY_URL)
    chosen = plan.category != UNSORTED_CATEGORY_NAME
    value = attempted if error else (plan.category if chosen else "")
    classes = ["name-cell-input"]
    if chosen and not error:
        classes.append("is-chosen")
    if error:
        classes.append("is-invalid")
    cell = [
        wrap,
        '<div class="name-cell">',
        f'<form class="name-cell-form" method="post" action="{url}"'
        f' hx-post="{url}" hx-target="#{cell_id}" hx-swap="outerHTML"'
        ' hx-trigger="change, submit" hx-sync="this:replace">',
        f'<input type="hidden" name="csrf_token" value="{esc(csrf_token)}">',
        f'<input type="hidden" name="set_name" value="{esc(plan.name)}">',
        f'<input type="text" name="category" class="{" ".join(classes)}" value="{esc(value)}"'
        f' placeholder="{UNSORTED_CATEGORY_NAME}" list="{CATEGORY_DATALIST_ID}"'
        f' aria-label="Category for the pack set {esc(plan.name)}"'
        ' autocomplete="off" spellcheck="false"'
        f'{' aria-invalid="true"' if error else ""}>',
        "</form>",
        "</div>",
    ]
    if error:
        cell.append(f'<p class="name-cell-error" role="alert">{esc(error)}</p>')
    elif plan.category_note:
        cell.append(_category_note(plan.category_note))
    cell.append("</div>")
    return "".join(cell)


def render_pack_set_tags_cell(
    plan: PackSetPlan,
    *,
    csrf_token: str,
    error: str = "",
    oob: bool = False,
) -> str:
    """The tags of the pack a set makes.

    A tag lands on the whole pack whichever archive's row it was typed
    on, so the set's row is the one place that says so. Not a store of
    its own: what is shown is every tag any archive in the set carries
    (PackSetPlan.tags), and an edit here writes through to each archive
    (webui/routes_admin_precheck.py). That keeps every tag typed before
    the set existed in view, and a set that fails to build during the
    run leaves each of its separate packs tagged.

    The same chips, box and base.html queue as render_tags_cell: the
    box is never swapped, so tags can be typed one Enter after another."""
    cell_id = esc(pack_set_tags_cell_id(plan.name))
    if not plan.merges:
        return (
            f'<div class="tags-cell" id="{cell_id}"{_OOB if oob else ""}>'
            f"{_ON_THE_ARCHIVES_ROW if plan.archive_count == 1 else ''}</div>"
        )
    chips_id = esc(pack_set_tag_chips_id(plan.name))
    through_the_queue = f' data-tag-target="{chips_id}"'
    hidden = (
        f'<input type="hidden" name="csrf_token" value="{esc(csrf_token)}">'
        f'<input type="hidden" name="set_name" value="{esc(plan.name)}">'
    )
    label = esc(plan.name)
    remove_url = esc(PACK_SET_TAGS_REMOVE_URL)
    cell = [f'<div class="tags-cell" id="{cell_id}"{_OOB if oob else ""}>', f'<div class="tag-chips" id="{chips_id}">']
    for tag in plan.tags:
        cell.append(
            f'<span class="tag-chip">{esc(tag)}'
            f'<form method="post" action="{remove_url}"{through_the_queue}>'
            f'{hidden}<input type="hidden" name="name" value="{esc(tag)}">'
            f'<button type="submit" class="tag-drop" title="Take this tag off the pack {label}"'
            f' aria-label="Take the tag {esc(tag)} off the pack set {label}">&times;</button>'
            "</form></span>"
        )
    if error:
        cell.append(f'<p class="name-cell-error" role="alert">{esc(error)}</p>')
    cell.append("</div>")
    cell.append(
        f'<form class="tag-add" method="post" action="{esc(PACK_SET_TAGS_ADD_URL)}"{through_the_queue}>'
        f"{hidden}"
        f'<input type="text" id="{esc(pack_set_tag_input_id(plan.name))}" name="name" list="{TAGS_DATALIST_ID}"'
        f' placeholder="Add tags" title="A comma between names adds several at once"'
        f' aria-label="Add tags to the pack set {label}" autocomplete="off" spellcheck="false">'
        "</form>"
    )
    cell.append("</div>")
    return "".join(cell)


def _pack_set_name_cell(plan, *, editable: bool, csrf_token: str) -> str:
    """The set's own name, as a box that renames every member at once.

    Worth its own form rather than leaving the operator to correct each
    member's cell: a five-member set is otherwise five corrections, each
    of which can be mistyped exactly the way the first one was.

    The .name-cell wrapper is load-bearing, not decoration. It is what
    `.name-cell .name-cell-input` needs to outrank the global
    `form input[type="text"]` rule (0,2,0 against 0,1,1) - and that rule
    caps a text field at **320px**, which at its own 0.95rem is 42
    characters. Without the wrapper this box came out 320px wide in a
    column built for 59 characters, cutting "Legend of the Vanada Monks
    - Across the Rivers" off mid-word. It is the same 320px trap the
    Renamed box fell into three times over (style.css, the comment above
    that rule); this box now escapes it the same way, which also gets it
    the table's own type and the `--renamed-ch` width promise, so the
    two editable boxes on the page are the same box."""
    if not editable:
        return esc(plan.name)
    url = esc(PACK_SET_RENAME_URL)
    return (
        '<div class="name-cell">'
        f'<form class="name-cell-form" method="post" action="{url}"'
        f' hx-post="{url}" hx-target="#{PACK_SETS_ELEMENT_ID}" hx-swap="outerHTML"'
        ' hx-trigger="change, submit" hx-sync="this:replace">'
        f'<input type="hidden" name="csrf_token" value="{esc(csrf_token)}">'
        f'<input type="hidden" name="old_name" value="{esc(plan.name)}">'
        f'<input type="text" name="new_name" class="name-cell-input is-hand-set"'
        f' value="{esc(plan.name)}" aria-label="Name of the pack set {esc(plan.name)}"'
        ' autocomplete="off" spellcheck="false"></form></div>'
    )


def _renamed_cell(up, *, editable: bool, csrf_token: str, refused: RefusedName | None, warning: str) -> str:
    """The Renamed column: a name, or a real form holding one.

    Editable only in the WebUI (render_dry_run_html is the browser-only
    renderer - the CLI's report is text or JSON), and only for a PLANNED
    unit, because a name is a decision about a folder that is going to
    exist. A needs-attention unit has nothing to name yet."""
    name = up.destination.stl_tmp_folder_name if up.destination else ""
    if not editable or up.destination is None:
        css = " renamed-diff" if name and name != up.unit.display_name else ""
        return f'<span class="{css.strip()}">{esc(name)}</span>' if css else esc(name)
    return render_name_cell(up, csrf_token=csrf_token, refused=refused, warning=warning)


#: An isometric cube, drawn once and tinted by `currentColor` - three
#: faces from one colour, so a green STL and an orange 3MF are the same
#: shape and differ only in the way the operator is being asked to read
#: them. Inline SVG rather than a glyph, which is new for this codebase
#: and deliberate: there is no cube in any font this project can rely on,
#: and "a simple green cube" was asked for by shape.
_CUBE_SVG = (
    '<svg viewBox="0 0 16 16" width="15" height="15" aria-hidden="true" focusable="false">'
    '<path d="M8 1 15 5 8 9 1 5Z" fill="currentColor"/>'
    '<path d="M1 5 8 9 8 15 1 11Z" fill="currentColor" opacity=".72"/>'
    '<path d="M15 5 15 11 8 15 8 9Z" fill="currentColor" opacity=".45"/>'
    "</svg>"
)

#: A crate, light enough that the volume count sits ON it and stays
#: readable - which is the whole point of the icon: one glance says
#: "archive", and the number says whether it is one file or five that
#: have to have arrived before the run can touch it.
_ARCHIVE_SVG = (
    '<svg viewBox="0 0 16 16" width="15" height="15" aria-hidden="true" focusable="false">'
    # The body first, so the lid overhangs it rather than the other way
    # round - that overhang is most of what says "crate" at 15 px.
    '<path d="M2.4 5.8h11.2v7.8H2.4Z" fill="currentColor" opacity=".14"/>'
    '<path d="M2.4 5.8h11.2v7.8H2.4Z" fill="none" stroke="currentColor" stroke-width="1.2"/>'
    '<path d="M1.3 2.4h13.4v3.4H1.3Z" fill="currentColor" opacity=".85"/>'
    # The strap down the middle. Two bytes of SVG, and it is the
    # difference between "a box" and "a box somebody closed".
    '<path d="M6.7 5.8h2.6v3.1H6.7Z" fill="currentColor" opacity=".55"/>'
    "</svg>"
)

#: A folder, for a unit that arrived already unpacked.
_FOLDER_SVG = (
    '<svg viewBox="0 0 16 16" width="15" height="15" aria-hidden="true" focusable="false">'
    '<path d="M1.5 3h4.3l1.4 1.7h7.3V13.5h-13Z" fill="currentColor" opacity=".55"/>'
    "</svg>"
)

#: A page with a folded corner, for the cell that carries the source
#: filename. It is the only thing left of the Original column.
_FILE_SVG = (
    '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" focusable="false">'
    '<path d="M3.5 1.5h6l3.2 3.2V14.5h-9.2Z" fill="currentColor" opacity=".18"/>'
    '<path d="M3.5 1.5h6l3.2 3.2V14.5h-9.2Z" fill="none" stroke="currentColor" stroke-width="1.1"/>'
    '<path d="M9.5 1.6V4.8h3.1" fill="none" stroke="currentColor" stroke-width="1.1"/>'
    "</svg>"
)

#: Three crates stacked, two below and one on top, for a pack set's row:
#: the archive's crate several times over, at its size and in its colour,
#: so the count beside it reads the same way.
_STACK_SVG = (
    '<svg viewBox="0 0 16 16" width="15" height="15" aria-hidden="true" focusable="false">'
    '<path d="M1.2 9h6.2v5.8H1.2ZM8.6 9h6.2v5.8H8.6ZM4.9 1.6h6.2v5.8H4.9Z" fill="currentColor" opacity=".14"/>'
    '<path d="M1.2 9h6.2v5.8H1.2ZM8.6 9h6.2v5.8H8.6ZM4.9 1.6h6.2v5.8H4.9Z" fill="none"'
    ' stroke="currentColor" stroke-width="1.1"/>'
    # Each crate's lid, as on _ARCHIVE_SVG: what makes three squares boxes.
    '<path d="M1.2 9h6.2v1.8H1.2ZM8.6 9h6.2v1.8H8.6ZM4.9 1.6h6.2v1.8H4.9Z" fill="currentColor" opacity=".85"/>'
    "</svg>"
)

#: Which cube colour a model format gets. Two were asked for by name;
#: everything else in MODEL_EXTS is a cube too, in the muted colour,
#: because the shape is the useful half and inventing a sixth hue for
#: `.step` would make the two that mean something harder to spot.
_CUBE_COLOURS = {"stl": "is-stl", "3mf": "is-3mf"}


def _model_ext(unit) -> str:
    """The format this unit is, for the icon: the first source that is a
    model file, lowercased. Empty when it has none."""
    return next((s.ext.lower() for s in unit.sources if s.ext.lower() in MODEL_EXTS), "")


def _type_icon_cell(up) -> str:
    """What this unit IS, as a picture rather than a badge.

    Replaces the Type column. That column carried `_kind_label` - "Single
    archive", "Multipart archives", "Loose file(s)" - in a 13 rem box on
    every row, which is a lot of width for a fact that is the same on
    almost every row of a real batch, and none of it bears on the two
    decisions this table exists for: what the pack is called and what it
    is grouped with.

    The number on the archive crate is the one part that is NOT
    decoration: a multi-volume set cannot be extracted until every volume
    has arrived, so "3" against a unit is the operator's cue to check
    that three really are there.
    """
    unit = up.unit
    kind = unit.kind
    if kind is IntakeKind.LOOSE_DIRECTORY:
        return (
            '<td class="type-col"><span class="type-icon is-folder" '
            'title="A folder that arrived already unpacked">'
            f"{_FOLDER_SVG}</span></td>"
        )
    if kind is IntakeKind.LOOSE_FILE_GROUP:
        ext = _model_ext(unit)
        colour = _CUBE_COLOURS.get(ext, "is-other-model")
        label = f"{ext.upper()} file(s)" if ext else "Model file(s)"
        return (
            f'<td class="type-col"><span class="type-icon {colour}" title="{esc(label)}">'
            f"{_CUBE_SVG}</span></td>"
        )
    volumes = len(unit.multipart.parts) if unit.multipart is not None else 1
    plural = "" if volumes == 1 else "s"
    return (
        '<td class="type-col"><span class="type-icon is-archive" '
        f'title="Archive, {volumes} volume{plural}">{_ARCHIVE_SVG}'
        f'<span class="type-count">{volumes}</span></span></td>'
    )


def _original_name_cell(up) -> str:
    """The source filename, behind a file icon.

    Replaces the Original column, which was the second widest on the
    grid - 468 px on a real batch, measured from the longest filename in
    it - for something read once per row at most. It is still the thing
    an operator checks when a name looks wrong, so it is one hover away
    rather than gone.

    A native `title`, which is unusual here and is what was asked for
    ("displays the original file name when hovered over"). The two
    richer mechanisms on this page do not fit: the floating image panel
    is for pictures and switches its pointer events off, and the Notes
    panel is for text that is read and selected. A filename is glanced
    at.
    """
    name = esc(_original_name(up.unit))
    return (
        f'<td class="file-col"><span class="file-icon" title="{name}" '
        f'aria-label="Original filename: {name}" tabindex="0">{_FILE_SVG}</span></td>'
    )


def _cover_cell(up, *, deleted: bool = False) -> str:
    """The picture that arrived beside this archive, small enough to sit
    in a row, with the full-size one on the same floating panel every
    other thumbnail on the site uses (base.html's `data-preview`, after
    a second's dwell).

    WHY THE PRE-CHECK NEEDS A PICTURE AT ALL. This is where the operator
    decides what a pack will be called, and a filename is often no help
    at all: `向日葵笔壳_stls.zip` and `suport+lalele+gothic.zip` are both
    real units from the backlog, and between them they need two
    languages to read. The image downloaded beside the archive is what
    the decision is actually about, and it is already paired with the
    unit (discovery/scanner.py's `_pair_sidecars`) - it was simply never
    shown until the pack existed.

    THE FIRST ONE, when several arrived. The rest travel into the pack
    beside it and the cover rules pick between them once the pack
    exists; this column is showing the operator what they are naming,
    and a row of thumbnails is a worse answer to that than one picture.
    The `title` still names the file, so the one on screen can be told
    from the ones behind it.

    A VIDEO COUNTS AS A PICTURE. Some archives arrive with nothing but a
    turntable clip, and a frame of it is exactly what that pack's cover
    will be once it exists (execution/covers.py). The frame has to be
    DECODED rather than opened - 33-72 ms on the real sidecars in
    stl_dl, against 7-8 ms to shrink a real cover JPEG - so it is
    decoded once, at both sizes, and kept: see
    webui/precheck_posters.py. The still wins when a unit has both,
    because it is instant and it is the same shoot.

    WebUI only, which is what `editable` means here: the URL is served
    out of the pre-check that is still in the job slot, so an HTML
    report written to a file would carry links to pictures only a
    running server with that exact report can answer.

    A LONE PICTURE OR CLIP is its own picture (picture_of), on the
    *Attention required* table's Picture column. One its row has deleted
    (`deleted`) says so instead of asking for a file that is gone."""
    if deleted:
        return (
            '<td class="cover-cell"><div class="no-thumb" '
            'title="Deleted from the download folder"></div></td>'
        )
    if picture_of(up) is None:
        missing = "Not a picture" if up.unit.kind is IntakeKind.ORPHAN else "No picture arrived with this download"
        return f'<td class="cover-cell"><div class="no-thumb" title="{missing}"></div></td>'
    # The id is this unit's key in the report the server still holds, so
    # nothing about a filename reaches the URL - and quote() keeps it
    # that way for a unit_id that was handed in rather than hashed.
    base = f"/admin/import/units/{quote(up.unit.unit_id, safe='')}/cover"
    # NO `title`. With the picture's filename in it, the browser would
    # draw that native tooltip over the floating panel this same element
    # opens on a dwell - two tooltips fighting for one hover, one of
    # which is the enlarged picture somebody actually wants. The filename
    # is on the File cell two columns along, which is the cell whose
    # whole job it is. `data-preview-missing`: a picture that will not
    # load says so in the panel instead of closing it, and has the page
    # ask whether its pre-check is gone.
    return (
        f'<td class="cover-cell"><span data-preview="{esc(base)}?size=full"'
        f' data-preview-missing="{esc(COVER_MISSING_TEXT)}">'
        f'<img src="{esc(base)}?size=thumb" alt="" loading="lazy"></span></td>'
    )


def _notes_cell(up) -> str:
    """This unit's notes as a marker that shows them, not as the text
    itself.

    **This column is where the width was.** Measured over the live `stl_dl`, the
    joined notes of a real pre-check run to **147 characters**, median 77 - and
    every row spent its first note on the same sentence, `cover image: <the
    whole filename>`, up to 76 characters of it. The `Cover` cell's `title`
    already carries that filename for a pointer that rests on the picture, so
    the widest thing in the widest column was a second copy of something the row
    already said. The table is `table-layout: fixed` and this `<col>` absorbs
    whatever the sized ones leave, so that text was setting the width of the
    whole grid. The note itself went: the row's picture shows the cover, so the
    note only repeated it.

    The Category and the Tags columns need the room, so this column is not a
    paragraph.

    THE TEXT IS IN THE PAGE, not in an attribute and not fetched. It sits
    in a hidden sibling the script positions and shows - so the escaping
    is ordinary, several notes can be a real list rather than a joined
    string, and a note is one DOM node away from the row it belongs to
    rather than a round trip to a report the server may no longer hold.

    Shown as the Cover cell's large picture is, while the pointer rests on the
    cell (on a click alone until then). Still a `<button>`, not a span: the
    large picture is explicitly mouse-only and degrades to nothing, which is
    fine for a picture that is already on the row at thumbnail size; a note has
    no such fallback, so it has to be reachable by keyboard. A press on it keeps
    the note open. And the panel is inside the cell, so the pointer can move
    into it to select the text - `.hover-preview` sets `pointer-events: none`
    precisely so it cannot - and a filename in a note is a thing people copy.
    """
    if not up.notes:
        return '<td class="notes-col"><span class="no-notes"></span></td>'
    count = len(up.notes)
    label = "1 note" if count == 1 else f"{count} notes"
    items = "".join(f"<li>{esc(note)}</li>" for note in up.notes)
    return (
        f'<td class="notes-col">'
        f'<button type="button" class="note-link" aria-expanded="false">{label}</button>'
        f'<div class="note-body" hidden><ul>{items}</ul></div>'
        f"</td>"
    )


#: The two Planned units tables are laid out on ONE grid. Each <col>
#: carries the width, and the table is `table-layout: fixed` (see
#: style.css), because a table left to size its own columns sizes them
#: from ITS OWN rows: the longest Original name in the "renamed" table
#: has nothing to do with the longest in "unpacked as-is", so the
#: Renamed box in one table landed at a different x from the box in the
#: other, and the eye had to re-find the column at every section.
#:
#: Pack set is LAST of the editable columns: Category and Tags are
#: filled in for most archives before a run, and a pack set only for the
#: few that are one product in several downloads.
_PLANNED_COLGROUP = (
    '<colgroup><col class="col-type">{cover}<col class="col-file"><col class="col-renamed">'
    "{category}{library}{tech}{tags}{pack_set}"
    '<col class="col-size"><col class="col-size-est"><col class="col-notes"></colgroup>'
)

#: The Pack sets table is on this grid too, column for column, so its name
#: box stands at the same x as a planned row's. A set's row has a planned
#: row's twelve cells (render_pack_sets_html), which is what lets it share
#: their <colgroup>, their headings and their scroll box.


#: The Pack set column joins the same fixed grid when it is there at all,
#: for the same reason the other two are on it: two tables whose boxes
#: start at different x are two tables to re-find your place in.
_PACK_SET_COL = '<col class="col-pack-set">'

#: The Tags column, WebUI-only for the reason the Cover column is: the
#: chips in it are forms, and a form in an HTML file on disk posts to a
#: server that is not there.
_TAGS_COL = '<col class="col-tags">'

#: The Category column, straight after the Pack name and before Tags
#: (Pack set is at the end), WebUI-only for the reason Tags is: it is a
#: form.
_CATEGORY_COL = '<col class="col-category">'

#: The Library column, straight after Category and before Tags, and only with
#: two or more libraries a new pack can go to (library_column). Its width
#: arrives as --library-w, zero when it is absent, as Category's does.
_LIBRARY_COL = '<col class="col-library">'

#: The Tech column, straight after Library (after Category when there is
#: no Library) and before Tags, WebUI-only for the reason Category is: it
#: is a form. Its width arrives as --tech-w.
_TECH_COL = '<col class="col-tech">'

#: The Tech column's width, and the ONE place the number lives, as for
#: TAGS_COL_WIDTH: the longest option, "Resin", in a select with its
#: arrow, and the cell's padding.
TECH_COL_WIDTH = "5.5rem"

#: The Cover column, on the same grid and only in the WebUI - see
#: _cover_cell for why an HTML file on disk cannot have it.
_COVER_COL = '<col class="col-cover">'

#: Its width, and the ONE place the number lives: `.col-cover` takes it
#: from this custom property and both tables' min-width add it, so a
#: column that is not there contributes nothing rather than having to be
#: subtracted in two more calc()s.
COVER_COL_WIDTH = "4rem"

#: The Tags column's width, and the ONE place the number lives, for the
#: reason COVER_COL_WIDTH is: `.col-tags` takes it from this custom
#: property and the planned table's min-width adds it, so the column is
#: never narrowed on screen while still being reserved in the sum -
#: otherwise a column that looks narrower simply hands its width to its
#: neighbors.
TAGS_COL_WIDTH = "14rem"

#: Nothing narrower than this is a usable Renamed box, however short the
#: names in a particular batch happen to be — asked for directly: "a
#: minimum of 50 characters".
MIN_RENAMED_CHARS = 50

#: A floor for Category. Thirteen fits every category one library holds
#: but one ("Chibi and Funko Models"), and `_UNSORTED` with room to
#: spare - and it is what keeps the table inside a 1600px window with
#: the column added, which was the condition the column was asked for
#: under.
_MIN_CATEGORY_CHARS = 13

#: A floor for Pack set too. Narrower than Renamed on purpose: a set name is the
#: part several archives SHARE, so it is shorter than any of their own names by
#: construction - "Skellion", not "Skellion Supports". Wide enough for its own
#: heading and for the names one batch of downloads offers.
_MIN_PACK_SET_CHARS = 24


def _planned_column_chars(planned) -> tuple[int, int, int]:
    """(Renamed width, Pack set width, Category width), in characters, for
    the ONE grid both Planned units tables are drawn on.

    Original went with its column - the filename is on the File cell's
    tooltip now, which needs no width at all.

    Measured across every planned unit rather than per table, which is the
    whole point: the two tables are two sections of one list, and a reader
    scrolling from one into the other should find the Renamed box in the
    same place, not wherever that section's own longest filename happened
    to put it.

    Characters, not pixels: the widths land as `ch` (style.css), and `ch`
    is the width of a "0" in the table's own font - a little wider than
    the average letter in these names, so a name measured this way ends
    up with a small margin rather than clipped at the last character."""
    renamed = [len(up.destination.stl_tmp_folder_name) for up in planned if up.destination]
    pack_sets_in_use = [len(up.pack_set) for up in planned if up.pack_set]
    # The categories this report actually shows, not the whole vocabulary:
    # one library has "Vases, Pots, Planters, Bowls, Boxes" at 35
    # characters, and sizing every box for the longest category that MIGHT
    # be picked costs 110px of a table that was 1461px wide. The dropdown
    # shows full names whatever the box's width, and a long one scrolls
    # inside the box once picked, as an all-capitals name does.
    categories_in_use = [len(up.destination.category) for up in planned if up.destination]
    return (
        max([MIN_RENAMED_CHARS, *renamed]),
        max([_MIN_PACK_SET_CHARS, *pack_sets_in_use]),
        max([_MIN_CATEGORY_CHARS, *categories_in_use]),
    )


def _planned_rows(report: DryRunReport) -> list:
    """The units the two Planned units tables list.

    Not a download adding its new files to a pack already in the library: it
    becomes no pack, so it has no name, category or tags to choose, and it
    has its own section. Nor one a run deletes as it holds no model: its own
    section too."""
    return [
        up
        for up in report.unit_plans
        if up.outcome is UnitOutcome.PLANNED and up.adds_to is None and not deleted_as_holding_no_model(up)
    ]


def _planned_grid(report: DryRunReport, *, editable: bool) -> tuple[bool, str]:
    """(Whether the grid has a Library column, the custom properties its
    widths ride on) - for the Planned tables and the Packs from several
    archives table alike, which are one grid.

    Library is there with two or more libraries a new pack can go to, or
    when a set is held because the library chosen for it can no longer be
    written: its row is the one place to choose another, and a column one
    table has is a column both have. A planned row's cell in it is empty
    then (render_planned_units_html).

    A set's own category counts towards the Category width - it is shown
    in its row and on no planned one."""
    libraries = report.libraries
    held = [plan.library for plan in report.pack_sets if _held_for_its_library(plan)]
    with_library = editable and libraries is not None and (library_column(libraries) or bool(held))
    renamed_ch, pack_set_ch, category_ch = _planned_column_chars(_planned_rows(report))
    category_ch = max([category_ch, *(len(plan.category) for plan in report.pack_sets if plan.merges)])
    cover_w = COVER_COL_WIDTH if editable else "0rem"
    tags_w = TAGS_COL_WIDTH if editable else "0rem"
    # The column's whole width as one custom property, zero when the
    # column is not there - the same arrangement as --cover-w and
    # --tags-w, so the <col> and the min-width sum read one number and a
    # column that is absent is not reserved. 2.6rem = the cell's 1.2rem of
    # padding + 1.4rem for the browser's own dropdown arrow, which Chrome
    # reserves inside the box (style.css).
    category_w = f"calc({category_ch} * 0.58em + 2.6rem)" if editable else "0rem"
    tech_w = TECH_COL_WIDTH if editable else "0rem"
    style = (
        f"--renamed-ch: {renamed_ch}; "
        f"--pack-set-ch: {pack_set_ch}; --cover-w: {cover_w}; --tags-w: {tags_w}; "
        f"--category-ch: {category_ch}; --category-w: {category_w}; --tech-w: {tech_w}; "
        f"--library-w: {_library_w(libraries, with_library, held)}"
    )
    return with_library, style


def _planned_colgroup(*, editable: bool, with_library: bool) -> str:
    return _PLANNED_COLGROUP.format(
        cover=_COVER_COL if editable else "",
        pack_set=_PACK_SET_COL if editable else "",
        category=_CATEGORY_COL if editable else "",
        library=_LIBRARY_COL if with_library else "",
        tech=_TECH_COL if editable else "",
        tags=_TAGS_COL if editable else "",
    )


def _planned_heading(*, editable: bool, with_library: bool, name: str = "Pack name") -> str:
    # The first and third headings are blank on purpose: an icon column
    # whose heading is a word is a column heading twice the width of its
    # own contents. `name` is the name column's: the Pack sets table's is
    # "Pack set name", since what its box names is the set.
    return (
        "<tr><th></th>"
        + ("<th>Cover</th>" if editable else "")
        + f"<th></th><th>{name}</th>"
        + ("<th>Category</th>" if editable else "")
        + ("<th>Library</th>" if with_library else "")
        + ("<th>Tech</th><th>Tags</th><th>Pack set</th>" if editable else "")
        + "<th>Actual size</th>"
        "<th>Estimated unpacked size</th><th>Notes</th></tr>"
    )


def render_planned_units_html(
    report: DryRunReport,
    *,
    editable: bool = False,
    csrf_token: str = "",
    refused: RefusedName | None = None,
    warnings: dict[str, str] | None = None,
    pack_set_refused: RefusedName | None = None,
    tag_errors: dict[str, str] | None = None,
    tag_vocabulary: Sequence[str] = (),
    category_vocabulary: Sequence[str] = (),
    pack_set_rename_error: str = "",
) -> str:
    """The Packs table, in one element, and the Pack sets section after it in
    the same scroll box (below every other section, on its grid).

    Its own function, and one element rather than two sections, because
    the whole block is what a full page load re-renders and what the
    dashboard hands to job_status.html.

    `warnings` is unit_id -> what is wrong with the name that unit is
    currently heading for (webui/routes_admin_precheck.py's _name_warnings). It
    arrives from the caller rather than being worked out here because
    two of the three answers are questions about the filesystem, and
    this module renders."""
    warnings = warnings or {}
    tag_errors = tag_errors or {}
    set_notes = pack_set_notes(report)
    planned = _planned_rows(report)


    # One <datalist> for every Tags box on the page, rendered with the
    # tables rather than per cell: the vocabulary is the same for all of
    # them, and 150 copies of it is 150 copies of the library's whole tag
    # list. Empty on a library that has never been tagged, which is not a
    # problem - the box is free text and the list fills itself in.
    vocabulary = ""
    if editable:
        options = "".join(f'<option value="{esc(name)}"></option>' for name in tag_vocabulary)
        vocabulary = f'<datalist id="{TAGS_DATALIST_ID}">{options}</datalist>'
        # `_UNSORTED` first: it is the default, and picking it is how a
        # choice is taken back - so it is the one option every box needs
        # whatever the library holds.
        categories = [UNSORTED_CATEGORY_NAME] + [
            name for name in category_vocabulary if name != UNSORTED_CATEGORY_NAME
        ]
        vocabulary += (
            f'<datalist id="{CATEGORY_DATALIST_ID}">'
            + "".join(f'<option value="{esc(name)}"></option>' for name in categories)
            + "</datalist>"
        )

    libraries = report.libraries
    with_library, grid_style = _planned_grid(report, editable=editable)
    # A Library column only a held set needs (_planned_grid): its cell on
    # a planned row is empty, as there is nothing to choose between.
    library_choices = library_column(libraries)

    def _planned_table(units) -> str:
        rows = [
            '<table class="report-table report-table-planned report-grid">',
            _planned_colgroup(editable=editable, with_library=with_library),
            _planned_heading(editable=editable, with_library=with_library),
        ]
        for up in units:
            renamed = _renamed_cell(
                up,
                editable=editable,
                csrf_token=csrf_token,
                refused=refused,
                warning=warnings.get(up.unit.unit_id, ""),
            )
            actual_size = format_size(up.space_estimate.compressed_size_bytes) if up.space_estimate else ""
            est_size = ""
            if up.space_estimate:
                est_size = format_size(up.space_estimate.estimated_extracted_bytes)
                if not up.space_estimate.is_exact:
                    # Not measured from the archive's real contents (a
                    # DASH_DASH_NNN split, a duplicate-pair's redundant
                    # archive, or a listing failure) - a ratio-based
                    # guess, flagged so it never reads as authoritative
                    # as an exact number.
                    est_size = f"~{est_size}"
            editable_cells = ""
            if editable:
                cell = _pack_set_cell(
                    up,
                    editable=editable,
                    csrf_token=csrf_token,
                    refused=pack_set_refused,
                    note=set_notes.get(up.unit.unit_id, ""),
                )
                library = ""
                if with_library:
                    library = (
                        '<td class="library-col">'
                        f"{render_library_cell(up, libraries=libraries, csrf_token=csrf_token)}</td>"
                        if library_choices
                        else '<td class="library-col"></td>'
                    )
                editable_cells = (
                    '<td class="category-col">'
                    f"{render_category_cell(up, csrf_token=csrf_token)}"
                    "</td>"
                    f"{library}"
                    f'<td class="technology-col">{render_technology_cell(up, csrf_token=csrf_token)}</td>'
                    f'<td class="tags-col">'
                    f"{render_tags_cell(up, csrf_token=csrf_token, error=tag_errors.get(up.unit.unit_id, ''))}"
                    "</td>"
                    f'<td class="pack-set-col">{cell}</td>'
                )
            cover = _cover_cell(up) if editable else ""
            if editable and overlap_choice_of(up) == "import" and up.content_verdict.pack is not None:
                # Still changeable once planned: the row got here by
                # "Import it as its own pack", and nothing else on it would
                # let that be taken back.
                renamed += render_overlap_cell(up, csrf_token=csrf_token, placed=PLANNED_ROW)
            rows.append(
                f"<tr>{_type_icon_cell(up)}{cover}{_original_name_cell(up)}"
                f"<td class=\"renamed-col\">{renamed}</td>"
                f"{editable_cells}"
                f"<td>{actual_size}</td><td>{est_size}</td>{_notes_cell(up)}</tr>"
            )
        rows.append("</table>")
        return "\n".join(rows)

    parts = [f'<div id="{PLANNED_UNITS_ELEMENT_ID}">', vocabulary]
    # Said above the tables only when there is no Library column to say it
    # under each pack: with one writable library, that library holding its
    # thumbnails is the whole story, and the page must say so.
    held = held_libraries_of(planned)
    if held and not library_column(report.libraries):
        where = held[0] if len(held) == 1 else f"{', '.join(held[:-1])} and {held[-1]}"
        parts.append(
            f'<p class="meta">The thumbnails of {esc(where)} are paused: '
            "the packs filed there wait for them until they are started on the Libraries page.</p>"
        )
    # ONE scroll box around both sections, not one each. The grid only
    # holds while both tables are scrolled to the same place, and two
    # scroll boxes side by side are scrolled independently - so on a
    # window narrower than the table, dragging one section sideways
    # would slide its Renamed column out of line with the other's, which
    # is the alignment this whole arrangement exists to keep. The two
    # measurements ride on it as custom properties, so both tables and
    # every <col> in them inherit the same numbers by construction - the
    # Pack sets table included, which is inside it.
    parts.append(f'<div class="table-scroll planned-scroll" style="{grid_style}">')
    # ONE section, "Packs", whether or not the naming chain changed a
    # name: every row shows that in its own name box, hand-set tinted.
    # Only when it has rows: the Summary already says Planned 0.
    if planned:
        parts.append('<section class="report-section">')
        # How the name boxes work, behind a (?) beside the heading, where it
        # was a paragraph above the table.
        packs_help = _help("packs-help", "About pack names", _PACKS_HELP) if editable else ""
        parts.append(f"<h4>Packs ({len(planned)}){packs_help}</h4>")
        parts.append(_planned_table(planned))
        parts.append("</section>")
    # Last, so a set given its first archive, or another, grows below the
    # rows being worked on rather than pushing them down. In this scroll
    # box, so it scrolls sideways with the tables it lines up with.
    parts.append(
        render_pack_sets_html(
            report, editable=editable, csrf_token=csrf_token, rename_error=pack_set_rename_error
        )
    )
    parts.append("</div>")
    parts.append("</div>")
    return "\n".join(parts)


def _json_default(obj):
    if hasattr(obj, "value"):  # Enum
        return obj.value
    if hasattr(obj, "isoformat"):  # datetime
        return obj.isoformat()
    if hasattr(obj, "__fspath__"):  # Path
        return str(obj)
    raise TypeError(f"not JSON serializable: {type(obj)!r}")


def render_json(report: DryRunReport) -> str:
    def unit_plan_dict(up):
        d = {
            "kind": up.unit.kind.value,
            "display_name": up.unit.display_name,
            "unit_id": up.unit.unit_id,
            "total_size_bytes": up.unit.total_size_bytes,
            "outcome": up.outcome.value,
            "needs_attention_reasons": [r.value for r in up.needs_attention_reasons],
            "notes": up.notes,
            "pack_set": up.pack_set,
        }
        if up.destination:
            d["destination"] = {
                "stl_tmp_folder_name": up.destination.stl_tmp_folder_name,
                "stl_out_path": str(up.destination.stl_out_path) if up.destination.stl_out_path else None,
                # Which library that is.
                "library": up.library.label if up.library else None,
            }
            # The print technology its pack gets, and what its files
            # said.
            d["technology"] = up.technology
            d["found_technology"] = up.found_technology
        if up.space_estimate:
            se = up.space_estimate
            d["space_estimate"] = {
                "compressed_size_bytes": se.compressed_size_bytes,
                "expansion_ratio_used": se.expansion_ratio_used,
                "estimated_extracted_bytes": se.estimated_extracted_bytes,
                "sufficient": se.sufficient,
                "headroom_bytes": se.headroom_bytes,
                "stl_out_headroom_bytes": se.stl_out_headroom_bytes,
                "short_shares": list(se.short_shares),
            }
        if up.content_verdict is not None:
            # Every count the verdict was decided on, so a script reading
            # this sees the numbers and not only the sentence the pre-check
            # wrote from them.
            d["content"] = asdict(up.content_verdict)
        if up.adds_to is not None:
            # The pack its new files go into, when the operator chose that.
            d["adds_to"] = asdict(up.adds_to)
        if up.same_archive is not None:
            # The pack whose archive it is, when that is all that is
            # known, and whether a run may delete it.
            d["same_archive"] = asdict(up.same_archive)
            d["delete_approved"] = up.delete_approved
        if up.no_model is not None:
            # It holds no model, and what its library's option does with
            # it.
            d["no_model"] = {**asdict(up.no_model), "goes": deleted_as_holding_no_model(up)}
        return d

    data = {
        "source_root": str(report.source_root),
        "generated_at": report.generated_at.isoformat(),
        "elapsed_seconds": report.elapsed_seconds,
        "summary": {
            "total_units": report.summary.total_units,
            "planned_count": report.summary.planned_count,
            "no_model_count": report.summary.no_model_count,
            "already_in_library_count": report.summary.already_in_library_count,
            "needs_attention_count": report.summary.needs_attention_count,
            "by_kind": {k.value: v for k, v in report.summary.by_kind.items()},
            "by_needs_attention_reason": {k.value: v for k, v in report.summary.by_needs_attention_reason.items()},
            "total_estimated_extracted_bytes": report.summary.total_estimated_extracted_bytes,
            "total_dataset_size_bytes": report.summary.total_dataset_size_bytes,
        },
        "unit_plans": [unit_plan_dict(up) for up in report.unit_plans],
        "names_not_read": report.names_not_read,
        "pack_sets": [
            {
                "name": plan.name,
                "member_unit_ids": plan.member_unit_ids,
                "ready": plan.ready,
                "blocked_by": [
                    {
                        "archive": blocker.display_name,
                        "why": blocker.why,
                        "permanent": blocker.permanent,
                        "needs_a_name": blocker.needs_a_name,
                    }
                    for blocker in plan.blocked_by
                ],
                "lone": plan.lone,
                "destination": str(plan.destination) if plan.destination else None,
                "warning": plan.warning,
                "category": plan.category,
                "library": plan.library.label if plan.library else None,
                "tags": plan.tags,
                "technology": plan.technology,
            }
            for plan in report.pack_sets
        ],
    }
    return json.dumps(data, indent=2, default=_json_default)


def _pack_set_outcome(formed) -> str:
    """What the run did for one set, in one word or two.

    "Built" is wrong for a set holding a single archive: nothing was
    merged, because a merge of one is a rename and the Renamed box
    already did that. What happened is that the cover was attached to
    the pack the archive made on its own.
    """
    if not formed.formed:
        return "NOT built"
    return "built" if formed.pack_count > 1 else "cover attached"


def render_run_report_text(report: RunReport) -> str:
    lines: list[str] = []
    lines.append(f"=== Run {report.run_id}: {report.source_root} -> {report.stl_tmp_root} ===")
    lines.append(f"Generated: {report.generated_at.isoformat()}")
    lines.append("")
    s = report.summary
    extracted, unrecorded = _split_unrecorded(report)
    # Spelled out so the count and the tables below add up: extracted_count
    # includes units whose files reached stl_out but whose packs row was
    # refused, and those are listed in their own section, not with the
    # successes.
    unrecorded_note = f" ({len(unrecorded)} not recorded)" if unrecorded else ""
    lines.append(f"Total intake units: {s.total_units}")
    partial = [r for r in report.results if r.missing_files]
    partial_note = f" ({len(partial)} partial)" if partial else ""
    lines.append(f"  Extracted:          {s.extracted_count}{unrecorded_note}{partial_note}")
    lines.append(f"  Already in library: {_in_library_summary(report)}")
    added = _added_to_packs(report)
    if added:
        lines.append(f"  Added to packs:     {len(added)}")
    if s.no_model_count:
        lines.append(f"  Held no model:      {s.no_model_count}")
    lines.append(f"  Failed:             {s.failed_count}")
    lines.append(f"  Skipped:            {s.skipped_count + len(report.names_not_read)}")
    # Only when there is one - see the HTML renderer for why this row
    # alone is conditional.
    if s.cancelled_count:
        lines.append(f"  Not reached:        {s.cancelled_count} (the run was stopped)")
    if report.not_listed:
        lines.append(f"  Not on Prepare's list: {len(report.not_listed)}")
    lines.append("")

    if report.pack_sets:
        lines.append("--- Pack sets ---")
        for formed in report.pack_sets:
            lines.append(f"  {formed.name}: {_pack_set_outcome(formed)} ({formed.pack_count} pack(s))")
            if formed.detail:
                lines.append(f"      {formed.detail}")
        lines.append("")

    failed = [r for r in report.results if r.outcome is RealUnitOutcome.FAILED]
    if failed:
        lines.append("--- Failed units ---")
        for r in failed:
            lines.append(f"  [{r.unit.kind.value}] {r.unit.display_name} -> {r.error_detail}")
        lines.append("")

    if unrecorded:
        lines.append("--- Extracted but not recorded in the library ---")
        for r in unrecorded:
            lines.append(f"  [{r.unit.kind.value}] {r.unit.display_name} -> {r.error_detail}")
        lines.append("  The files are in the library folder. Refresh the library to add them.")
        lines.append("")

    if partial:
        # Above "Extracted units" and below "Failed", because that is
        # what it is: a success the reader has to be told about. A pack
        # that is quietly missing two files is the one outcome here
        # nobody would go looking for.
        lines.append("--- Partially extracted units (the pack is in the library) ---")
        for r in partial:
            missing_bytes = sum(size for _path, size, _reason in r.missing_files)
            lines.append(
                f"  [{r.unit.kind.value}] {r.unit.display_name} -> "
                f"{_files(len(r.missing_files))} the archive could not deliver "
                f"({format_size(missing_bytes)})"
            )
            for relative_path, size, reason in r.missing_files:
                lines.append(f"      {relative_path} ({format_size(size)}, {reason})")
        lines.append("")

    # "Extracted units" stands above "Skipped units": what was actually
    # done is more interesting than what wasn't.
    lines.append("--- Extracted units ---")
    for r in extracted:
        dest = r.destination.stl_out_path if r.destination and r.destination.stl_out_path else "?"
        speed = format_speed(r.extracted_size_bytes, r.elapsed_seconds)
        size_info = (
            f"{format_size(r.original_size_bytes)} -> {format_size(r.extracted_size_bytes)}, "
            f"{format_elapsed(r.elapsed_seconds)}" + (f", {speed}" if speed else "")
        )
        flag = f" [PARTIAL: {len(r.missing_files)} missing]" if r.missing_files else ""
        lines.append(f"  [{r.unit.kind.value}] {r.unit.display_name}{flag} ({size_info}) -> {dest}")
    lines.append("")

    if added:
        lines.append("--- Added to packs already in the library ---")
        for r in added:
            lines.append(f"  [{r.unit.kind.value}] {r.unit.display_name} -> {r.note}")
        lines.append("")

    renamed = [r for r in report.results if r.names_read]
    if renamed:
        lines.append("--- Names read in an old code page ---")
        for r in renamed:
            for was, now in r.names_read:
                lines.append(f"  {r.unit.display_name}: {was} -> {now}")
        lines.append("")

    all_skipped = [r for r in report.results if r.outcome is RealUnitOutcome.SKIPPED]
    already_in_library = [r for r in all_skipped if _is_already_in_library_only(r.needs_attention_reasons)]
    # Kept out of "Skipped units" for the same reason already-in-library
    # is - a download that has not finished is not something the run
    # could have done anything about.
    still_downloading = [r for r in all_skipped if _is_still_downloading_only(r.needs_attention_reasons)]
    # The third application of that same rule.
    not_reached = [r for r in all_skipped if _is_run_cancelled_only(r.needs_attention_reasons)]
    # A download deleted as it held no model: done as its library's
    # option says, not skipped.
    no_model = [r for r in all_skipped if r.needs_attention_reasons == [NeedsAttentionReason.HOLDS_NO_MODEL]]
    skipped = [
        r
        for r in all_skipped
        if not _is_already_in_library_only(r.needs_attention_reasons)
        and not _is_still_downloading_only(r.needs_attention_reasons)
        and not _is_run_cancelled_only(r.needs_attention_reasons)
        and r not in no_model
    ]

    if no_model:
        lines.append("--- Held no model ---")
        for r in no_model:
            lines.append(f"  [{r.unit.kind.value}] {r.unit.display_name} - {r.note}")
        lines.append("")

    if already_in_library:
        lines.append("--- Already in library ---")
        for r in already_in_library:
            what = f" - {r.note}" if r.note else " - skipped"
            lines.append(f"  [{r.unit.kind.value}] {r.unit.display_name}{what}")
        lines.append("")

    if still_downloading:
        lines.append("--- Still downloading or incomplete (skipped, nothing touched) ---")
        for r in still_downloading:
            lines.append(f"  [{r.unit.kind.value}] {r.unit.display_name}")
        lines.append("")

    if not_reached:
        lines.append("--- Not reached: the run was stopped (nothing touched) ---")
        for r in not_reached:
            lines.append(f"  [{r.unit.kind.value}] {r.unit.display_name}")
        lines.append("")

    if report.not_listed:
        lines.append("--- Not on Prepare's list: left for the next Prepare (nothing touched) ---")
        for name in report.not_listed:
            lines.append(f"  {name}")
        lines.append("")

    if skipped or report.names_not_read:
        lines.append("--- Skipped items (Attention required in Prepare) ---")
        for r in skipped:
            reasons = ", ".join(reason.value for reason in r.needs_attention_reasons)
            lines.append(f"  [{r.unit.kind.value}] {r.unit.display_name} -> {reasons}")
        for name in report.names_not_read:
            lines.append(f"  {name} -> name not UTF-8 ({NAME_NOT_READ})")
        lines.append("")

    return "\n".join(lines)


def render_run_summary_html(report: RunReport) -> str:
    """The run's Summary, which the Run tab's (i) shows on hover:
    *Items* where it said *Dataset items*, as Prepare's does."""
    s = report.summary
    _extracted, unrecorded = _split_unrecorded(report)
    unrecorded_note = f" ({len(unrecorded)} not recorded)" if unrecorded else ""
    partial = [r for r in report.results if r.missing_files]
    partial_note = f" ({len(partial)} partial)" if partial else ""
    parts: list[str] = [
        '<table class="report-table report-table-kv pipeline-summary-table"><tbody>',
        f"<tr><th>Items</th><td>{s.total_units}</td></tr>",
        f"<tr><th>Extracted</th><td>{s.extracted_count}{unrecorded_note}{partial_note}</td></tr>",
        f"<tr><th>Already in library</th><td>{_in_library_summary(report)}</td></tr>",
        f"<tr><th>Failed</th><td>{s.failed_count}</td></tr>",
        f"<tr><th>Skipped</th><td>{s.skipped_count + len(report.names_not_read)}</td></tr>",
    ]
    added = _added_to_packs(report)
    if added:
        parts.append(f"<tr><th>Added to packs</th><td>{len(added)}</td></tr>")
    if s.no_model_count:
        parts.append(f"<tr><th>Held no model</th><td>{s.no_model_count}</td></tr>")
    # Conditional, alone among these rows. The others describe an
    # ordinary run and are worth printing as zero; this one is only ever
    # non-zero on a run somebody stopped, and a permanent "Not reached:
    # 0" would be a row about nothing on every report the tool has ever
    # produced.
    if s.cancelled_count:
        parts.append(f"<tr><th>Not reached</th><td>{s.cancelled_count}</td></tr>")
    # Conditional for the same reason.
    if report.not_listed:
        parts.append(f"<tr><th>Not on Prepare's list</th><td>{len(report.not_listed)}</td></tr>")
    parts.append("</tbody></table>")
    return "".join(parts)


def render_run_report_html(report: RunReport) -> str:
    """WebUI-facing table rendering of a RunReport - same treatment as
    render_dry_run_html, same reasoning. Its Summary is behind the Run
    tab's (i) (render_run_summary_html)."""
    extracted, unrecorded = _split_unrecorded(report)
    partial = [r for r in report.results if r.missing_files]
    added = _added_to_packs(report)
    parts: list[str] = [
        '<div class="report">',
        f'<p class="meta">Run {esc(report.run_id)}</p>',
    ]

    if report.pack_sets:
        # Above the failures, because a set that did not form is usually
        # explained by one of them and the reader should meet the pack
        # they asked for before the archive that stopped it.
        parts.append('<section class="report-section">')
        parts.append(f"<h4>Pack sets ({len(report.pack_sets)})</h4>")
        parts.append('<div class="table-scroll"><table class="report-table">')
        parts.append("<tr><th>Pack</th><th>Built from</th><th>Result</th></tr>")
        for formed in report.pack_sets:
            if formed.formed:
                result = (
                    f'<span class="pack-set-ready">{_pack_set_outcome(formed).capitalize()} '
                    f"at {esc(str(formed.destination))}</span>"
                )
                if formed.detail:
                    result += f"<br>{esc(formed.detail)}"
            else:
                result = f"Not built: {esc(formed.detail)}"
            parts.append(
                f"<tr><td>{esc(formed.name)}</td><td>{formed.pack_count}&nbsp;"
                f"{'pack' if formed.pack_count == 1 else 'packs'}</td>"
                f'<td class="report-desc">{result}</td></tr>'
            )
        parts.append("</table></div>")
        parts.append("</section>")

    failed = [r for r in report.results if r.outcome is RealUnitOutcome.FAILED]
    if failed:
        parts.append('<section class="report-section">')
        parts.append(f"<h4>Failed items ({len(failed)})</h4>")
        parts.append('<div class="table-scroll"><table class="report-table">')
        parts.append("<tr><th>Item</th><th>Error</th></tr>")
        for r in failed:
            item = f"{_unit_badge(r.unit)} {esc(r.unit.display_name)}"
            parts.append(f"<tr><td>{item}</td><td>{esc(r.error_detail)}</td></tr>")
        parts.append("</table></div>")
        parts.append("</section>")

    if unrecorded:
        parts.append('<section class="report-section">')
        parts.append(f"<h4>Not listed in the library yet ({len(unrecorded)})</h4>")
        parts.append(
            '<p class="meta">The files of these packs are in the library folder, but the library could not '
            "list the packs. Refresh the library to add them. The downloads are still in the download "
            "folder.</p>"
        )
        parts.append('<div class="table-scroll"><table class="report-table">')
        parts.append("<tr><th>Item</th><th>Problem</th></tr>")
        for r in unrecorded:
            item = f"{_unit_badge(r.unit)} {esc(r.unit.display_name)}"
            parts.append(f"<tr><td>{item}</td><td>{esc(r.error_detail)}</td></tr>")
        parts.append("</table></div>")
        parts.append("</section>")

    if partial:
        parts.append('<section class="report-section">')
        parts.append(f"<h4>Partial packs ({len(partial)})</h4>")
        parts.append(
            '<p class="meta">These packs are in the library without the files listed here, because their '
            "archives are damaged.</p>"
        )
        parts.append('<div class="table-scroll"><table class="report-table">')
        parts.append("<tr><th>Item</th><th>Missing</th></tr>")
        for r in partial:
            item = f"{_unit_badge(r.unit)} {esc(r.unit.display_name)}"
            missing_bytes = sum(size for _path, size, _reason in r.missing_files)
            listed = "<br>".join(
                f'<span class="missing-file">{esc(path)}</span> '
                f"({esc(format_size(size))}, {esc(reason)})"
                for path, size, reason in r.missing_files
            )
            parts.append(
                f"<tr><td>{item}</td><td>{_files(len(r.missing_files))}, "
                f"{esc(format_size(missing_bytes))}<br>{listed}</td></tr>"
            )
        parts.append("</table></div>")
        parts.append("</section>")

    # "Extracted units" stands above "Skipped units" (and "Already in
    # library"): what was actually done is more interesting than what
    # wasn't.
    parts.append('<section class="report-section">')
    parts.append(f"<h4>Imported items ({len(extracted)})</h4>")
    if extracted:
        parts.append('<div class="table-scroll"><table class="report-table">')
        parts.append(
            "<tr><th>Type</th><th>Original</th><th>Original size</th><th>Unpacked size</th>"
            "<th>Time</th><th>Speed</th></tr>"
        )
        for r in extracted:
            kind = _unit_badge(r.unit)
            original = esc(r.unit.display_name)
            original_size = format_size(r.original_size_bytes)
            extracted_size = format_size(r.extracted_size_bytes)
            proc_time = format_elapsed(r.elapsed_seconds)
            speed = format_speed(r.extracted_size_bytes, r.elapsed_seconds)
            parts.append(
                f"<tr><td>{kind}</td><td>{original}</td><td>{original_size}</td><td>{extracted_size}</td>"
                f"<td>{proc_time}</td><td>{speed}</td></tr>"
            )
        parts.append("</table></div>")
    else:
        parts.append('<p class="meta">None.</p>')
    parts.append("</section>")

    if added:
        parts.append('<section class="report-section">')
        parts.append(f"<h4>Added to packs already in the library ({len(added)})</h4>")
        parts.append('<div class="table-scroll"><table class="report-table">')
        parts.append("<tr><th>Item</th><th>Pack</th><th>What the run did</th></tr>")
        for r in added:
            item = f"{_unit_badge(r.unit)} {esc(r.unit.display_name)}"
            parts.append(
                f'<tr><td>{item}</td><td>{esc(r.added_to)}</td><td class="report-desc">{esc(r.note)}</td></tr>'
            )
        parts.append("</table></div>")
        parts.append("</section>")

    # Each file or folder whose name was not UTF-8, read in a DOS code
    # page on the way in.
    renamed = [r for r in report.results if r.names_read]
    if renamed:
        count = sum(len(r.names_read) for r in renamed)
        parts.append('<section class="report-section">')
        parts.append(f"<h4>Names read in an old code page ({count})</h4>")
        parts.append(
            '<p class="meta">An old program wrote these names in a code page, and the library takes only '
            "UTF-8, so the tool translated each name. The old names show such characters as \\xNN.</p>"
        )
        parts.append('<div class="table-scroll"><table class="report-table">')
        parts.append("<tr><th>Item</th><th>Was</th><th>Now</th></tr>")
        for r in renamed:
            item = f"{_unit_badge(r.unit)} {esc(r.unit.display_name)}"
            for was, now in r.names_read:
                parts.append(
                    f'<tr><td>{item}</td><td class="report-desc">{esc(was)}</td>'
                    f'<td class="report-desc">{esc(now)}</td></tr>'
                )
        parts.append("</table></div>")
        parts.append("</section>")

    all_skipped = [r for r in report.results if r.outcome is RealUnitOutcome.SKIPPED]
    already_in_library = [r for r in all_skipped if _is_already_in_library_only(r.needs_attention_reasons)]
    # Kept out of "Skipped units" for the same reason already-in-library
    # is - a download that has not finished is not something the run
    # could have done anything about.
    still_downloading = [r for r in all_skipped if _is_still_downloading_only(r.needs_attention_reasons)]
    # The third application of that same rule.
    not_reached = [r for r in all_skipped if _is_run_cancelled_only(r.needs_attention_reasons)]
    no_model = [r for r in all_skipped if r.needs_attention_reasons == [NeedsAttentionReason.HOLDS_NO_MODEL]]
    skipped = [
        r
        for r in all_skipped
        if not _is_already_in_library_only(r.needs_attention_reasons)
        and not _is_still_downloading_only(r.needs_attention_reasons)
        and not _is_run_cancelled_only(r.needs_attention_reasons)
        and r not in no_model
    ]

    if no_model:
        parts.append('<section class="report-section">')
        parts.append(f"<h4>Held no model ({len(no_model)})</h4>")
        parts.append('<div class="table-scroll"><table class="report-table">')
        parts.append("<tr><th>Item</th><th>What the run did</th></tr>")
        for r in no_model:
            item = f"{_unit_badge(r.unit)} {esc(r.unit.display_name)}"
            parts.append(f'<tr><td>{item}</td><td class="report-desc">{esc(r.note)}</td></tr>')
        parts.append("</table></div>")
        parts.append("</section>")

    if already_in_library:
        parts.append('<section class="report-section">')
        parts.append(f"<h4>Already in library ({len(already_in_library)})</h4>")
        parts.append('<div class="table-scroll"><table class="report-table">')
        # What the run did with each, when it did something: deleted it,
        # every file proven to be in a pack, or kept it and why.
        with_notes = any(r.note for r in already_in_library)
        parts.append("<tr><th>Item</th>" + ("<th>What the run did</th>" if with_notes else "") + "</tr>")
        for r in already_in_library:
            item = f"{_unit_badge(r.unit)} {esc(r.unit.display_name)}"
            did = f'<td class="report-desc">{esc(r.note or "Skipped.")}</td>' if with_notes else ""
            parts.append(f"<tr><td>{item}</td>{did}</tr>")
        parts.append("</table></div>")
        parts.append("</section>")

    if still_downloading:
        parts.append('<section class="report-section">')
        parts.append(f"<h4>Still downloading or incomplete ({len(still_downloading)})</h4>")
        parts.append(
            '<p class="meta">The run left these downloads alone. Press Prepare again when they have '
            "finished.</p>"
        )
        parts.append('<div class="table-scroll"><table class="report-table">')
        parts.append("<tr><th>Item</th><th>State</th></tr>")
        for r in still_downloading:
            item = f"{_unit_badge(r.unit)} {esc(r.unit.display_name)}"
            state = " ".join(_reason_badge(reason.value) for reason in r.needs_attention_reasons)
            parts.append(f"<tr><td>{item}</td><td>{state}</td></tr>")
        parts.append("</table></div>")
        parts.append("</section>")

    if not_reached:
        parts.append('<section class="report-section">')
        parts.append(f"<h4>Not reached: the run was stopped ({len(not_reached)})</h4>")
        parts.append(
            '<p class="meta">These downloads are still in the download folder, with the names and choices '
            "you gave them. Run again to import them.</p>"
        )
        # Names only. The whole point of this list is that nothing
        # happened to any of them, so a Reason column would print the
        # same badge a few thousand times to say what the heading says
        # once - the same shape "Already in library" uses.
        parts.append('<div class="table-scroll"><table class="report-table">')
        parts.append("<tr><th>Item</th></tr>")
        for r in not_reached:
            item = f"{_unit_badge(r.unit)} {esc(r.unit.display_name)}"
            parts.append(f"<tr><td>{item}</td></tr>")
        parts.append("</table></div>")
        parts.append("</section>")

    if report.not_listed:
        # Downloads the run's own scan found that its Prepare had not
        # listed. Names only, as Not reached: nothing happened to any of
        # them.
        parts.append('<section class="report-section">')
        parts.append(f"<h4>Not on Prepare's list ({len(report.not_listed)})</h4>")
        parts.append(
            '<p class="meta">These downloads arrived or changed after Prepare, and are still in the '
            "download folder. Press Prepare to list them.</p>"
        )
        parts.append('<div class="table-scroll"><table class="report-table">')
        parts.append("<tr><th>Item</th></tr>")
        for name in report.not_listed:
            parts.append(f"<tr><td>{esc(name)}</td></tr>")
        parts.append("</table></div>")
        parts.append("</section>")

    if skipped or report.names_not_read:
        count = len(skipped) + len(report.names_not_read)
        parts.append('<section class="report-section">')
        parts.append(f"<h4>Skipped items: Attention required in Prepare ({count})</h4>")
        parts.append('<div class="table-scroll"><table class="report-table">')
        parts.append("<tr><th>Item</th><th>Issue</th></tr>")
        for r in skipped:
            item = f"{_unit_badge(r.unit)} {esc(r.unit.display_name)}"
            reasons = _issue_badges(r.unit, r.needs_attention_reasons)
            # Where a pack left in stl_tmp is, and what took its place.
            if r.error_detail:
                reasons += f' <span class="meta">{esc(r.error_detail)}</span>'
            parts.append(f"<tr><td>{item}</td><td>{reasons}</td></tr>")
        for name in report.names_not_read:
            badge = _badge(NAME_NOT_READ_LABEL, "badge badge-reason")
            parts.append(
                f'<tr><td>{esc(name)}</td><td>{badge} <span class="meta">{esc(NAME_NOT_READ)}</span></td></tr>'
            )
        parts.append("</table></div>")
        parts.append("</section>")

    parts.append("</div>")
    return "\n".join(parts)


def render_run_report_json(report: RunReport) -> str:
    def result_dict(r):
        d = {
            "kind": r.unit.kind.value,
            "display_name": r.unit.display_name,
            "unit_id": r.unit.unit_id,
            "outcome": r.outcome.value,
            "needs_attention_reasons": [reason.value for reason in r.needs_attention_reasons],
            "error_detail": r.error_detail,
            "operation_summary": r.operation_summary,
            "original_size_bytes": r.original_size_bytes,
            "extracted_size_bytes": r.extracted_size_bytes,
            "elapsed_seconds": r.elapsed_seconds,
            "note": r.note,
            "source_deleted": r.source_deleted,
            "added_to": r.added_to,
            "names_read": [list(pair) for pair in r.names_read],
        }
        if r.destination:
            d["destination"] = {
                "stl_tmp_folder_name": r.destination.stl_tmp_folder_name,
                # In the run's own folder.
                "stl_tmp_path": str(report.stl_tmp_root / r.destination.stl_tmp_folder_name),
                "stl_out_path": str(r.destination.stl_out_path) if r.destination.stl_out_path else None,
            }
        return d

    data = {
        "run_id": report.run_id,
        "source_root": str(report.source_root),
        "stl_tmp_root": str(report.stl_tmp_root),
        "generated_at": report.generated_at.isoformat(),
        "summary": {
            "total_units": report.summary.total_units,
            "extracted_count": report.summary.extracted_count,
            "already_in_library_count": report.summary.already_in_library_count,
            "failed_count": report.summary.failed_count,
            "skipped_count": report.summary.skipped_count,
            "cancelled_count": report.summary.cancelled_count,
            "no_model_count": report.summary.no_model_count,
        },
        "results": [result_dict(r) for r in report.results],
        "names_not_read": report.names_not_read,
        "not_listed": report.not_listed,
    }
    return json.dumps(data, indent=2, default=_json_default)
