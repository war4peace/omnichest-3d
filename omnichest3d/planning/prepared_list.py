"""What one Prepare listed, for the run pressed after it: the downloads,
their files as they were, and the pictures put with each.

**A download is listed as Prepare saw it**. Until then it was listed by
its `unit_id` alone, which is made of its files' names, so a run filed
whatever kept its name: a download that was still arriving at Prepare,
which had no name or category box yet; a folder that had grown; another
archive saved under the same name, under the name typed for the first.
Now each file's size and date are kept, and a folder's count, total and
newest date, and a download that differs in any of them waits for the
next Prepare.

**A picture is listed with its download.** One that arrives after
Prepare, named after a download of the list, stays in the download folder
with its name in the run's report, and so does one Prepare listed
elsewhere, unless the admin has put it with the download since.

**A pack set waits for a member left out.** The operator said that these
downloads are one pack, and a set built without one of them cannot take
it in later without nesting it a level deeper
(planning/dryrun.hold_incomplete_pack_sets).
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from omnichest3d.discovery.models import IntakeUnit, SourceFile, unit_id_of
from omnichest3d.report.models import DryRunReport, PackSetBlocker, PackSetPlan

#: A file's size and date, and what a folder holds (SourceFile.contents).
Stamp = tuple[int, int, tuple[int, int, int] | None]

#: Why a pack set waits for a member the run leaves out, after
#: "Waiting for <its name>: ".
CHANGED = "it changed after Prepare"


@dataclass(frozen=True)
class Listed:
    """One download of the list."""

    name: str = ""
    files: frozenset[str] = frozenset()
    pictures: frozenset[str] = frozenset()
    pack_set: str = ""


@dataclass(frozen=True)
class PreparedList:
    """By `unit_id`, the downloads; by name, every file of theirs. Empty,
    it lists nothing, and a run files nothing."""

    downloads: Mapping[str, Listed] = field(default_factory=dict)
    files: Mapping[str, Stamp] = field(default_factory=dict)

    def has(self, file: SourceFile) -> bool:
        """Whether Prepare saw this very file, as it is now."""
        return self.files.get(file.name) == stamp_of(file)


@dataclass
class Found:
    """What a run's own scan makes of the list."""

    #: The downloads to file, each with the pictures it was listed with.
    units: list[IntakeUnit]
    #: The names of what is left for the next Prepare.
    left: list[str]
    #: Each pack set with a member left out, and those members.
    waiting: dict[str, list[PackSetBlocker]]


def stamp_of(file: SourceFile) -> Stamp:
    # A folder's own date is left out: it says that an entry was made or
    # removed in it, which its contents say too.
    return (file.size_bytes, 0, file.contents) if file.is_dir else (file.size_bytes, file.mtime_ns, None)


def of(report: DryRunReport | None) -> PreparedList:
    """The list a finished Prepare's report is, in any of its sections.

    With each picture it listed under *Pictures added to a pack*, a
    download's passenger there and no row of its own: one taken back
    since is a lone picture to the run's scan, and was on the list. The
    pack sets are the report's as it is now, after every edit of the
    page."""
    downloads: dict[str, Listed] = {}
    files: dict[str, Stamp] = {}
    for plan in report.unit_plans if report is not None else ():
        unit = plan.unit
        pictures = [sidecar.file for sidecar in (*unit.cover_images, *unit.cover_videos)]
        files.update((file.name, stamp_of(file)) for file in (*unit.sources, *pictures))
        downloads[unit.unit_id] = Listed(
            name=unit.display_name,
            files=frozenset(file.name for file in unit.sources),
            pictures=frozenset(file.name for file in pictures),
            pack_set=plan.pack_set,
        )
        for sidecar in (*unit.cover_images, *unit.cover_videos):
            if sidecar.by_hand or sidecar.suggested:
                downloads[unit_id_of((sidecar.file,))] = Listed(
                    name=sidecar.file.name, files=frozenset({sidecar.file.name})
                )
    return PreparedList(downloads, files)


def find(prepared: PreparedList, units: Iterable[IntakeUnit]) -> Found:
    """The run's scan, `units`, as the list allows it."""
    units = list(units)
    kept: list[IntakeUnit] = []
    left: list[str] = []
    for unit in units:
        listed = prepared.downloads.get(unit.unit_id)
        if listed is None or not all(prepared.has(source) for source in unit.sources):
            left.append(unit.display_name)
            continue
        late = {
            sidecar.file.name
            for sidecar in (*unit.cover_images, *unit.cover_videos)
            if not (prepared.has(sidecar.file) and (sidecar.by_hand or sidecar.file.name in listed.pictures))
        }
        if late:
            left += late
            unit = dataclasses.replace(
                unit,
                cover_images=tuple(s for s in unit.cover_images if s.file.name not in late),
                cover_videos=tuple(s for s in unit.cover_videos if s.file.name not in late),
            )
        kept.append(unit)
    return Found(kept, sorted(left, key=str.lower), _waiting(prepared, units, kept))


def _waiting(
    prepared: PreparedList, units: list[IntakeUnit], kept: list[IntakeUnit]
) -> dict[str, list[PackSetBlocker]]:
    """The listed members of a pack set that are left out, by their set.
    One whose files are all gone from the download folder is no member
    any more (dryrun.describe_pack_sets)."""
    filed = {unit.unit_id for unit in kept}
    here = {source.name for unit in units for source in unit.sources}
    waiting: dict[str, list[PackSetBlocker]] = {}
    for unit_id, listed in prepared.downloads.items():
        if listed.pack_set and unit_id not in filed and listed.files & here:
            waiting.setdefault(listed.pack_set, []).append(PackSetBlocker(unit_id, listed.name, CHANGED))
    return waiting


def hold(sets: list[PackSetPlan], waiting: dict[str, list[PackSetBlocker]]) -> list[PackSetPlan]:
    """`sets` with each one that waits for a member left out held for it."""
    return [
        dataclasses.replace(plan, ready=False, lone=False, blocked_by=[*plan.blocked_by, *waiting[plan.name]])
        if plan.name in waiting
        else plan
        for plan in sets
    ]
