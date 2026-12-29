"""Multi-part archive grouping and completeness verification.

The rules here were checked against a folder of real downloads: 6 complete
groups (5 `.partN.rar` + 1 `--NNN`) and one incomplete, whose only volume
was `...part09.rar`. That one is a trap: a lone `part09.rar` is trivially
"contiguous" with itself, so the sequence must be required to START at the
convention's first part.

Kept as pure functions operating on filenames/sizes only — no filesystem
access here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from omnichest3d.constants import ARCHIVE_EXTS, MODEL_EXTS
from omnichest3d.discovery.models import ArchiveConvention, MultipartGroup, SourceFile

RE_PART = re.compile(r"^(?P<base>.+)\.part(?P<num>\d+)\.rar$", re.IGNORECASE)
RE_DASHDASH = re.compile(r"^(?P<base>.+)--(?P<num>\d+)\.(?P<ext>zip|rar|7z)$", re.IGNORECASE)
RE_7Z_NUM = re.compile(r"^(?P<base>.+)\.(?P<num>\d{3,})$")  # name.001, name.002
RE_RNN = re.compile(r"^(?P<base>.+)\.r(?P<num>\d{2,})$", re.IGNORECASE)  # classic sidecar .r00, .r01
# PKZIP spanned volumes: name.z01, name.z02, ... with the FINAL volume
# named name.zip. Distinct from RE_7Z_NUM's name.001 and from RE_RNN's
# name.r00 by the letter, so the three cannot collide.
RE_SPLIT_ZIP = re.compile(r"^(?P<base>.+)\.z(?P<num>\d{2,})$", re.IGNORECASE)

# The same `partN.rar` shape written with any other separator - or none -
# where the convention wants a dot: `Pack_part1.rar`, `Pack - part 2.rar`.
# Deliberately NOT part of classify_multipart_candidate below, and not a
# convention of its own. On filenames alone this pattern is too loose to
# trust: a standalone archive whose title merely ends that way would be
# swallowed into a group that does not exist. It is consulted only by
# discovery/scanner.py, and only for a file whose own RAR header has
# already stated that it IS a volume of a set - the name then supplies
# the two things the header cannot, WHICH set a volume belongs to and
# what that set is called, and its part number is checked against the
# header's volume number rather than believed. See architecture.md,
# "Volume sets the filename does not announce".
RE_LOOSE_PART = re.compile(r"^(?P<base>.+[ ._+-])part[ ._-]*(?P<num>\d+)\.rar$", re.IGNORECASE)


def _ext_of(name: str) -> str:
    return name.rsplit(".", 1)[1].lower() if "." in name else ""


def _base_noext(name: str) -> str:
    return name.rsplit(".", 1)[0] if "." in name else name


def multipart_display_name(base: str, convention: ArchiveConvention, group: MultipartGroup) -> str:
    """The dict-key base_name (and MultipartGroup.base_name, same value)
    doubles as the real filename execution/concat.py concatenates parts
    into before extraction - for DASH_DASH_NNN specifically that value
    MUST include the real archive extension (e.g. "Derek Dalen.zip"),
    since concat.py's output needs a real extension for the extractor to
    recognize the format. That makes it unsafe to use directly as a
    user-facing display_name for this one convention (real bug: a
    DASH_DASH_NNN pack's name showed up in the WebUI/CLI reports with its
    ".zip" still attached). Strips exactly the real extension of the
    group's own files (known precisely from SourceFile.ext, not guessed
    via a generic "strip after the last dot", which would wrongly mangle
    a title containing a literal version-number dot like "v1.0.2"). The
    other three conventions never append an extension to their base name
    in the first place, so this is a no-op for them.
    """
    if convention is not ArchiveConvention.DASH_DASH_NNN:
        return base
    ext = group.parts[0].ext
    suffix = f".{ext}"
    if ext and base.lower().endswith(suffix.lower()):
        return base[: -len(suffix)]
    return base


@dataclass(frozen=True)
class _Candidate:
    convention: ArchiveConvention
    base_name: str
    part_number: int


def classify_multipart_candidate(filename: str) -> _Candidate | None:
    """Classify a single filename against the known multi-part conventions.
    Returns None if it doesn't match any convention at all (it may still
    turn out to be a classic-.rNN base .rar, resolved separately in
    group_and_verify since that requires seeing the whole file list).
    """
    m = RE_PART.match(filename)
    if m:
        return _Candidate(ArchiveConvention.PART_N_RAR, m.group("base"), int(m.group("num")))

    m = RE_DASHDASH.match(filename)
    if m:
        base = f"{m.group('base')}.{m.group('ext')}"
        return _Candidate(ArchiveConvention.DASH_DASH_NNN, base, int(m.group("num")))

    m = RE_RNN.match(filename)
    if m:
        return _Candidate(ArchiveConvention.CLASSIC_RNN, m.group("base"), int(m.group("num")))

    m = RE_SPLIT_ZIP.match(filename)
    if m:
        return _Candidate(ArchiveConvention.SPLIT_ZIP, m.group("base"), int(m.group("num")))

    m = RE_7Z_NUM.match(filename)
    if m:
        ext = _ext_of(filename)
        if ext not in ARCHIVE_EXTS and ext not in MODEL_EXTS:
            return _Candidate(ArchiveConvention.SEVEN_Z_NATIVE, m.group("base"), int(m.group("num")))

    return None


def classify_loose_rar_part(filename: str) -> _Candidate | None:
    """A `partN.rar` name written with the wrong separator, reported as
    an ordinary PART_N_RAR candidate because that is exactly what it
    turns out to be: `unrar` finds the next volume of such a set on its
    own, by incrementing the trailing digits of the name it was given
    (confirmed against the real 3.000 GiB
    `..._stats_part1.rar`/`_part2.rar` pair - `unrar l` on part 1 spans
    both volumes and exits 0). So the set needs no new convention, no
    rename, and no branch in dispatch, freespace or completeness, all of
    which already do the right thing for PART_N_RAR.

    **Only meaningful for a file already confirmed to be a volume by its
    own header** - see RE_LOOSE_PART above for why this must never be
    reached from classify_multipart_candidate.
    """
    m = RE_LOOSE_PART.match(filename)
    if m is None:
        return None
    # The separator is part of the match, so it does not survive into the
    # base name and from there into the pack's folder name.
    base = m.group("base").rstrip(" ._+-")
    if not base:
        return None
    return _Candidate(ArchiveConvention.PART_N_RAR, base, int(m.group("num")))


def build_multipart_group(
    convention: ArchiveConvention,
    base_name: str,
    numbered_parts: list[tuple[int, SourceFile]],
    *,
    header_confirmed: bool = False,
    needs_volume_links: bool = False,
    joined_because: str = "",
) -> MultipartGroup:
    """Assemble one group and decide whether it is complete.

    The single place that decision is made. Two callers reach it -
    group_and_verify below, and discovery/scanner.py's header-confirmed
    recovery pass - and a completeness rule written out longhand in both
    would be a rule that only holds until the day they disagreed. The
    expected sequence starts at the convention's own expected_start, so
    a lone high-numbered part is incomplete rather than trivially
    contiguous with itself (see ArchiveConvention.expected_start).
    """
    parts_sorted = sorted(numbered_parts, key=lambda p: p[0])
    numbers = tuple(n for n, _f in parts_sorted)
    expected = tuple(range(convention.expected_start, numbers[-1] + 1))
    return MultipartGroup(
        convention=convention,
        base_name=base_name,
        parts=tuple(f for _n, f in parts_sorted),
        part_numbers=numbers,
        is_complete=numbers == expected,
        missing_numbers=tuple(sorted(set(expected) - set(numbers))),
        header_confirmed=header_confirmed,
        needs_volume_links=needs_volume_links,
        joined_because=joined_because,
    )


def group_and_verify(files: list[SourceFile]) -> tuple[dict[tuple[ArchiveConvention, str], MultipartGroup], set[str]]:
    """Two-pass grouping over the files at the top level of stl_dl.

    Pass 1: classify every filename against the four regex conventions.
    Pass 2: re-examine leftover .rar and .zip files. A .rar whose base
    name matches an existing classic_rnn group is that group's base file
    (sentinel part number -1, sorting before .r00/.r01 without colliding
    with them). A .zip whose base name matches a split_zip group is that
    set's FINAL volume, the one carrying the central directory (sentinel
    0, so it sorts first - see ArchiveConvention.expected_start).
    Otherwise it stays a leftover: a standalone archive, or something
    else entirely.

    Both absorptions are what keeps a plain `Pack.zip` with no `.zNN`
    siblings a SINGLE_ARCHIVE - nothing is claimed unless the numbered
    volumes exist to claim it.

    Returns (groups keyed by (convention, base_name), set of filenames
    consumed into a group — including absorbed classic .rar bases).
    """
    by_name = {f.name: f for f in files}
    raw_groups: dict[tuple[ArchiveConvention, str], list[tuple[int, str]]] = {}
    leftovers: list[str] = []

    for f in files:
        cand = classify_multipart_candidate(f.name)
        if cand is None:
            leftovers.append(f.name)
            continue
        key = (cand.convention, cand.base_name)
        raw_groups.setdefault(key, []).append((cand.part_number, f.name))

    consumed: set[str] = set()
    for (_conv, _base), parts in raw_groups.items():
        consumed.update(name for _num, name in parts)

    # Pass 2: absorb the base/final file each sidecar convention needs.
    for ext, conv, sentinel in (("rar", ArchiveConvention.CLASSIC_RNN, -1), ("zip", ArchiveConvention.SPLIT_ZIP, 0)):
        bases = {base for (c, base) in raw_groups if c is conv}
        for name in leftovers:
            if _ext_of(name) == ext and _base_noext(name) in bases:
                raw_groups[(conv, _base_noext(name))].append((sentinel, name))
                consumed.add(name)

    groups: dict[tuple[ArchiveConvention, str], MultipartGroup] = {}
    for (conv, base), parts in raw_groups.items():
        groups[(conv, base)] = build_multipart_group(
            conv, base, [(num, by_name[name]) for num, name in parts]
        )

    return groups, consumed
