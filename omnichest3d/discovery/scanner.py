"""Full discovery/classification pass over stl_dl's top level.

Order (see architecture.md, "Intake units"; the grouping of loose files
by their stem is called rule 6 below): multipart grouping first
(consumes matched files), each set its names propose put to its own
files (discovery/volume_sets.py) -> directories are matched against
archive basenames for the duplicate-pair case (an archive whose basename
matches an existing directory is folded into that DUPLICATE_PAIR unit
rather than also becoming its own SINGLE_ARCHIVE/MULTIPART_ARCHIVE_GROUP
unit) -> a same-stem image beside any of those is claimed as that unit's
cover image or cover video, then a second pass places the files whose
names only match once both have been through the naming chain, and a
third the ones named after a unit plus a short tag (see _pair_sidecars)
-> remaining archive-extension files become SINGLE_ARCHIVE -> remaining
loose files go through rule-6 case-insensitive stem grouping. A file
whose name has no extension takes the one its first bytes name, so
`Belfort_v1`, a zip, is a single archive; and a file left alone whose
name does not say picture or clip, but whose first bytes do, is one.

Nothing here writes. Beyond os.scandir and os.stat it reads the files a
name alone cannot settle: a set's headers and ends, and the listing of a
numbered piece, before a set of volumes is trusted
(discovery/volume_sets.py); a `.rar`'s own header, for the volumes no
name announces; the first bytes of a file named as Finder and Explorer
name their own, which is passed over once they say it is one; and the
first bytes of every picture or clip beside a download, of every file
with no extension, and of every file left alone that its name does not
call a picture or a clip.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import re
from collections.abc import Mapping
from pathlib import Path

from omnichest3d import access_problems, file_head, macos_metadata
from omnichest3d.constants import (
    ARCHIVE_EXTS,
    COVER_IMAGE_EXTS,
    MODEL_EXTS,
    VIDEO_SIDECAR_EXTS,
)
from omnichest3d.discovery.models import (
    ArchiveConvention,
    IntakeKind,
    IntakeUnit,
    MultipartGroup,
    Sidecar,
    SourceFile,
    unit_id_of,
)
from omnichest3d.discovery.multipart import (
    build_multipart_group,
    classify_loose_rar_part,
    multipart_display_name,
)
from omnichest3d.discovery.rar_volume_chain import NotAChain, VolumeChain, verify_chain, without_download_suffix
from omnichest3d.discovery.rar_volume_header import probe_rar_volume
from omnichest3d.discovery.volume_sets import denied as denied_by_its_files
from omnichest3d.discovery.volume_sets import group as group_volume_sets
from omnichest3d.naming.marketing_strings import MarketingStringDB, load_default
from omnichest3d.naming.sanitize import pack_key
from omnichest3d.rendering import file_kind
from omnichest3d.locked_leftovers import holds_only_locked_leftovers, is_locked_leftover

logger = logging.getLogger(__name__)


def _ext_of(name: str) -> str:
    return name.rsplit(".", 1)[1].lower() if "." in name else ""


def _stem_of(name: str) -> str:
    return name.rsplit(".", 1)[0] if "." in name else name


def _folder_contents(path: Path) -> tuple[int, int, int]:
    """What an already-extracted folder holds: how many files, their real
    bytes together and their newest date (zero writes - os.walk + stat
    only). The bytes are the size of a LOOSE_DIRECTORY, which has no
    archive to measure a compressed size from: the folder IS the content."""
    files = total = newest = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for name in filenames:
            found = (Path(dirpath) / name).stat()
            files += 1
            total += found.st_size
            newest = max(newest, found.st_mtime_ns)
    return files, total, newest


def _recover_header_confirmed_rar_volumes(
    groups: dict[tuple[ArchiveConvention, str], MultipartGroup],
    consumed: set[str],
    files: list[SourceFile],
) -> None:
    """Group the `.rar` volumes whose FILENAMES announce nothing.

    Real bug found in stl_dl, and the mirror image of the sets
    discovery/volume_sets.py turns away: there, filenames claim a set
    that does not exist; here, a set exists that no filename claims.
    `Copper_Lantern's_Lodge_..._+_stats_part1.rar` (exactly 3.000 GiB)
    and its `_part2.rar` use an underscore where PART_N_RAR wants a dot,
    so they fell through as two independent SINGLE_ARCHIVE units.
    Extracting part 1 alone yields a pack short its final model, part 2
    alone yields a pack short everything before it, and a successful run
    then deletes both sources.

    **The header decides, the name only identifies.** Asked in that
    order deliberately:

    1. `probe_rar_volume` reads the archive's own main header. It states
       whether the file is a volume and, for RAR5, which one - facts a
       filename can only imply. Nothing here proceeds without it.
    2. Only then is the name consulted, for the one thing the header
       genuinely cannot supply: WHICH set a volume belongs to. A RAR
       volume carries no set identifier, so with several sets in one
       folder, names are the only thing that can tell their volumes
       apart.
    3. The two are then cross-checked. A name saying `part2` over a
       header saying volume 3 means one of them is wrong about a file
       that is 3 GB of somebody's money, so the group is not formed.
    4. And the set is put to its files as a set of plain `.partN.rar`
       names is (volume_sets.denied): two sets saved under one name can
       leave volume 1 of one beside volume 2 of the other, each numbered
       as its name says.

    Deliberately NOT formed from a single volume either. One volume of a
    set whose siblings are absent is not a group of one - it is a file
    the operator needs to know about, and planning/dryrun.py says so
    (UNGROUPED_RAR_VOLUME) rather than this pass quietly inventing a
    complete-looking group around it.

    The recovered group is an ordinary PART_N_RAR one, because that is
    what it is: `unrar` finds the next volume of such a set by
    incrementing the trailing digits of the name it was handed, so
    dispatch, freespace and completeness all already do the right thing
    with it and no rename is needed. Confirmed against the real pair -
    `unrar l` on part 1 spans both volumes, 288 entries, exit 0.

    Mutates groups/consumed in place.
    """
    candidates: dict[str, list[tuple[int, SourceFile]]] = {}
    for f in files:
        if f.name in consumed or f.ext != "rar":
            continue
        info = probe_rar_volume(f.path)
        if info is None or not info.is_volume:
            continue
        named = classify_loose_rar_part(f.name)
        if named is None:
            continue
        # RAR4 records no volume number at all, so there is nothing to
        # disagree with and the name is all there is to order by; RAR5
        # must agree.
        if info.volume_number is not None and info.volume_number != named.part_number:
            continue
        candidates.setdefault(named.base_name, []).append((named.part_number, f))

    for base, parts in candidates.items():
        key = (ArchiveConvention.PART_N_RAR, base)
        if key in groups or len(parts) < 2:
            continue
        found = build_multipart_group(ArchiveConvention.PART_N_RAR, base, parts, header_confirmed=True)
        if denied_by_its_files(found, files):
            continue
        groups[key] = found
        consumed.update(f.name for _num, f in parts)



def _join_volumes(
    groups: dict[tuple[ArchiveConvention, str], MultipartGroup],
    consumed: set[str],
    base: str,
    chain: VolumeChain,
    because: str,
) -> bool:
    """Record one proven set as an ordinary PART_N_RAR group, extracted
    through links. False when its key is somebody else's already."""
    key = (ArchiveConvention.PART_N_RAR, base)
    if key in groups:
        return False
    count = len(chain.parts)
    groups[key] = build_multipart_group(
        ArchiveConvention.PART_N_RAR,
        base,
        list(enumerate(chain.parts, start=1)),
        header_confirmed=True,
        needs_volume_links=True,
        joined_because=f"These {count} files are the volumes of one archive. {because}",
    )
    consumed.update(part.name for part in chain.parts)
    return True


def _recover_duplicate_named_rar_volumes(
    groups: dict[tuple[ArchiveConvention, str], MultipartGroup],
    consumed: set[str],
    files: list[SourceFile],
) -> None:
    """Group the volumes of a set a download manager saved under ONE name:
    `Name.rar`, `Name (2).rar`, `Name (3).rar`.

    The real case is `Frostcraft_Studio_…_The_Tithe.rar` and `… (2).rar`,
    volume 1 and volume 2 of one RAR5 set, which the partN pass above could
    not see because neither name says `part`. The ` (N)` a download
    manager adds is a fact about arrival order, not about volumes - a
    Telegram queue that works last-in-first-out can save volume 2 first -
    so it only proposes the set. rar_volume_chain.verify_chain decides it,
    from the files: RAR5 volume numbers exactly 1 to N, and every boundary
    continuous. Anything short of that forms no group, and each file stays
    what it was - a lone volume the pre-check says it cannot place.

    Mutates groups/consumed in place, like the passes before it."""
    leftover = [f for f in files if f.name not in consumed and f.ext == "rar"]
    # The names some file here carries with a " (N)" after it. A file is
    # asked only if it has one, or is the plain name one of those shares -
    # so an ordinary backlog of .rar files costs no probe here at all.
    suffixed = {
        without_download_suffix(_stem_of(f.name)).lower()
        for f in leftover
        if without_download_suffix(_stem_of(f.name)) != _stem_of(f.name)
    }
    families: dict[str, list[SourceFile]] = {}
    for f in leftover:
        stem = _stem_of(f.name)
        if without_download_suffix(stem).lower() not in suffixed:
            continue
        # A plain archive of the same name - the same download fetched
        # twice - is not a volume and stays what it is.
        info = probe_rar_volume(f.path)
        if info is None or not info.is_volume:
            continue
        families.setdefault(without_download_suffix(stem).lower(), []).append(f)
    for members in families.values():
        if len(members) < 2:
            continue
        chain = verify_chain(members)
        if isinstance(chain, NotAChain):
            logger.info("not joining %s as one RAR set: %s", ", ".join(sorted(f.name for f in members)), chain.why)
            continue
        base = without_download_suffix(_stem_of(chain.parts[0].name))
        _join_volumes(groups, consumed, base, chain, "Their names differ only by a number such as (2).")


def _recover_volumes_put_in_a_set(
    groups: dict[tuple[ArchiveConvention, str], MultipartGroup],
    consumed: set[str],
    files: list[SourceFile],
    volume_sets: Mapping[str, str],
) -> None:
    """Group the volumes the operator put in one pack set: the fallback for
    volumes whose names have nothing in common, where nothing but a person
    can say which set each is in.

    The set only says "these belong together"; rar_volume_chain.
    verify_chain still decides, from the files, exactly as for the
    " (N)" pass. Only the set's `.rar` files whose headers say they ARE
    volumes are asked - an ordinary archive in the same set stays a member
    of its own, and becomes one of the set's folders as before. A set whose
    volumes fail the checks forms no group.

    The joined unit is named after the set: it is the name the operator
    typed for exactly these files. Whether it stays a member of the set is
    planning/pack_sets.as_scanned's question, since only the whole scan can
    answer it."""
    by_set: dict[str, list[SourceFile]] = {}
    for f in files:
        if f.name in consumed or f.ext != "rar":
            continue
        name = volume_sets.get(unit_id_of((f,)))
        if name is None:
            continue
        info = probe_rar_volume(f.path)
        if info is None or not info.is_volume:
            continue
        by_set.setdefault(name, []).append(f)
    for set_name, members in by_set.items():
        if len(members) < 2:
            continue
        chain = verify_chain(members)
        if isinstance(chain, NotAChain):
            logger.info("not joining the pack set %r as one RAR set: %s", set_name, chain.why)
            continue
        _join_volumes(groups, consumed, set_name, chain, f"You put them in the pack set “{set_name}”.")


def _list_top_level(root: Path, names_read: Mapping[str, tuple[str, str]]) -> tuple[list[SourceFile], list[SourceFile]]:
    """Returns (files, directories) at the top level of root, each
    renamed one carrying what it was called (`names_read`)."""
    files: list[SourceFile] = []
    dirs: list[SourceFile] = []
    with os.scandir(root) as it:
        for entry in sorted(it, key=lambda e: e.name):
            # What a filesystem keeps for a handle still open after the
            # file was deleted is not a download, nor is a folder holding
            # nothing else: both go by themselves.
            if is_locked_leftover(entry.name):
                continue
            # A name that is not UTF-8 is one the folder would not let
            # planning/download_names.py rename: no unit id, row or page
            # can hold it, and the pre-check lists it apart.
            if not access_problems.nameable(entry.name):
                access_problems.logger.warning(
                    "left out %s in the download folder: its name is not UTF-8",
                    access_problems.shown(entry.path),
                )
                continue
            was, code_page = names_read.get(entry.name, ("", ""))
            st = entry.stat(follow_symlinks=False)
            if entry.is_file(follow_symlinks=False) and _left_by_a_file_manager(Path(entry.path), st.st_size):
                continue
            if entry.is_dir(follow_symlinks=False) and holds_only_locked_leftovers(Path(entry.path)):
                continue
            if entry.is_dir(follow_symlinks=False):
                dirs.append(
                    SourceFile(
                        name=entry.name,
                        path=Path(entry.path),
                        size_bytes=0,
                        ext="",
                        is_dir=True,
                        mtime_ns=st.st_mtime_ns,
                        contents=_folder_contents(Path(entry.path)),
                        read_from=was,
                        code_page=code_page,
                    )
                )
            else:
                ext, named_by = _ext_of(entry.name), ""
                if not ext and entry.is_file(follow_symlinks=False):
                    kind = _named_by_content(Path(entry.path), st.st_size)
                    if kind is not None:
                        ext, named_by = kind.ext, kind.what
                files.append(
                    SourceFile(
                        name=entry.name,
                        path=Path(entry.path),
                        size_bytes=st.st_size,
                        ext=ext,
                        mtime_ns=st.st_mtime_ns,
                        named_by=named_by,
                        read_from=was,
                        code_page=code_page,
                    )
                )
    return files, dirs


def _left_by_a_file_manager(path: Path, size: int) -> bool:
    """Whether a file came from a computer that showed the download folder,
    not from a download: Finder's `.DS_Store` and `._` files, Explorer's
    `Thumbs.db` and `desktop.ini`. The Import page's Open download folder
    shows the folder on the admin's computer, and a Mac's Finder left both
    of its own there at the first try: each would be an Unrecognized item,
    and `._Name.zip` an archive. The name says what to look at and the
    content decides, as everywhere else, so a download that only has such a
    name is still listed. An iCloud placeholder is listed too: it stands
    for a file that never arrived. Nothing is deleted."""
    from omnichest3d.execution import junk

    name = path.name
    if macos_metadata.is_macos_metadata_name(name):
        return macos_metadata.confirmed(path) in (
            macos_metadata.FORK,
            macos_metadata.FINDER_STATE,
            macos_metadata.FOLDER_ICON,
        )
    if junk.kind_of(name, size) is not junk.JunkKind.WINDOWS:
        return False
    try:
        head = file_head.read_head(path, junk.HEAD_BYTES)
    except OSError:
        return False
    return junk.confirmed(name, junk.JunkKind.WINDOWS, head)


def _named_by_content(path: Path, size: int):
    """A download whose name has no extension, classified by its first
    bytes: `Belfort_v1`, a 239 MB zip with its picture beside it, was two
    orphans, binned and deleted from stl_dl. An archive kind is then a
    single archive, a model kind anchors a group, a picture pairs as any
    picture does; the unit is still named after the file, and nothing is
    renamed in stl_dl."""
    from omnichest3d.execution import lost_extensions

    try:
        return lost_extensions.named_by_content(path, size)
    except OSError as exc:
        logger.warning("%s could not be read to say what it is: %s", path, exc)
        return None


def _sidecar_kinds(loose_files: list[SourceFile]) -> dict[str, str]:
    """{filename: "image" | "video"} for every file that could be a
    sidecar, read once so nothing is opened twice.

    EVERY one is read, not only `file_kind.AMBIGUOUS_EXTS`. Some vendors
    serve an MP4 as `.jpg`. Routed as an image it cannot be drawn, so the
    pre-check's Cover column showed nothing and its hover said to run the
    pre-check again. The narrow set is a cost decision for a whole
    LIBRARY (execution/covers.py: 120,062 `.jpg` in one library); the
    download folder holds a batch, and this is one sixteen-byte read per
    picture beside it. It also agrees with the run, which already reads
    every sidecar it copies and names it by what it is
    (execution/runner.py, file_kind.true_suffix).

    The extension is still the FALLBACK: a file that will not open, or
    whose leading bytes match nothing known, is what its name says it
    is. A sniff can only ever overrule a name here with positive
    evidence, which is the same bar `rendering/file_kind.py` sets for
    renaming one.
    """
    kinds: dict[str, str] = {}
    for f in loose_files:
        kind = sidecar_kind(f)
        if kind is not None:
            kinds[f.name] = kind
    return kinds


def sidecar_kind(f: SourceFile) -> str | None:
    """"image", "video", or None for a file no picture could be: the
    rule `_sidecar_kinds` applies to each file, by itself.

    Public for the pre-check's picture of a lone picture or clip - an
    ORPHAN, which carries no sidecar list to say which it is - so that
    row's picture is read by this same rule and not a second one."""
    by_name = "image" if f.ext in COVER_IMAGE_EXTS else "video" if f.ext in VIDEO_SIDECAR_EXTS else None
    if by_name is None:
        return None
    kind = file_kind.sniff(f.path, conclusive_only=True)
    if kind in file_kind.VIDEO_KINDS:
        return "video"
    if kind in file_kind.IMAGE_KINDS:
        return "image"
    return by_name


#: What the Description's note calls each kind a picture or clip is told
#: by (`SourceFile.named_by`), the article with it.
_SAID_OF: dict[str, str] = {
    "JPEG image": "a JPEG picture",
    "PNG image": "a PNG picture",
    "GIF image": "a GIF picture",
    "WebP image": "a WebP picture",
    "MP4 video": "an MP4 video",
    "QuickTime video": "a QuickTime video",
    "AVI video": "an AVI video",
    "ASF video": "a WMV video",
    "MPEG program stream": "an MPEG video",
    "MPEG video": "an MPEG video",
}


def _picture_by_content(f: SourceFile) -> SourceFile:
    """A file left alone, as a picture or clip when its first bytes say so
    and its name does not.

    `Ravenfell Miniatures August 2026.part1_6`, a JPEG saved without
    `.jpg`, was once an Unrecognized item with nothing to do but leave it.
    Told by its bytes, it gets what a lone picture has: the picture on its
    row, a "Cover of…" box and Delete…. Its `ext` becomes its format's, as
    a name with no dot gets one, so everything that asks a lone picture's
    extension (the row, a pack set's cover, the run that copies it into a
    pack under its pack's name with that extension) agrees; nothing is
    renamed in stl_dl.

    Only a file nothing else claimed: the pairing beside a download goes
    by names (_pair_sidecars), and a file whose name does not say picture
    is placed by the person, with its box - which the scan sets to the
    download its name fits, when exactly one does (_suggested_places).
    Only a signature long enough to be no accident (`conclusive_only`),
    and only a format the run can give an extension
    (file_kind.true_suffix): Matroska and WebM share one signature and two
    extensions, so neither is guessed."""
    if f.is_dir or f.ext in COVER_IMAGE_EXTS | VIDEO_SIDECAR_EXTS:
        return f
    kind = file_kind.sniff(f.path, conclusive_only=True)
    suffix = file_kind.true_suffix(kind) if kind in _SAID_OF else None
    if suffix is None:
        return f
    return dataclasses.replace(f, ext=suffix.lstrip("."), named_by=_SAID_OF[kind])


#: What may follow a unit's name for a picture to be that unit's too:
#: one letter, up to three digits, or a bracketed number, after at most
#: one space, `_`, `-` or `.` - so `X.part1a`, `Xb`, `X 2`, `X_03` and
#: `X (2)`, and never `X - Rear` or `X Painted`, which are words and
#: could as well be another pack's.
_SHORT_TAG = re.compile(r"[ ._-]?(?:[a-z]|[0-9]{1,3}|\([0-9]{1,3}\))")


def _tagged_unit(stem: str, pack_stems: dict[str, str]) -> str | None:
    """The one unit whose name - or one of whose volumes' names - this
    stem is, plus a short tag. None when no unit fits, or more than one
    does: two candidates for an inference is no answer, the same gate
    the normalised pass keeps."""
    fits = {
        unit_stem
        for named, unit_stem in pack_stems.items()
        if stem.startswith(named) and _SHORT_TAG.fullmatch(stem[len(named) :])
    }
    return fits.pop() if len(fits) == 1 else None


def _pair_sidecars(
    loose_files: list[SourceFile],
    pack_stems: dict[str, str],
    kinds: dict[str, str],
    want: str,
    marketing_db: MarketingStringDB,
    anchored: frozenset[str] = frozenset(),
    hand_placed: frozenset[str] = frozenset(),
) -> dict[str, list[Sidecar]]:
    """{lowercased pack stem: every file of this kind downloaded beside
    it, in filename order}.

    `pack_stems` maps every stem a sidecar might be NAMED after to the
    single stem its unit is KNOWN by. Usually those are the same string.
    They are not for a multi-part set, whose unit is known by the base
    name shared by its volumes while the image beside it was very often
    named after one particular volume - `..._stats_part1.jpg` sitting
    beside `..._stats_part1.rar` and `..._stats_part2.rar`. Mapping each
    volume's own stem to the group's keeps that an EXACT match, a fact
    about two filenames, instead of pushing it into the normalised pass
    below where it would be an inference (and a losing one: the naming
    chain does not strip a trailing `part1`, so the two keys differ and
    the image would be binned as an orphan).

    Most archives in stl_dl arrive with a same-stem file next to them - 17
    of the 22 pack-forming units in one batch of downloads brought an image,
    and 7 of the 25 in the second brought a VIDEO instead - and that file is
    where the pack's cover comes from (architecture.md, "Pack covers").

    **This has to happen before rule 1 fires, which is the whole reason it
    lives here.** A file beside an ARCHIVE has no MODEL_EXTS anchor to join,
    so step 5 below classifies it as an ORPHAN, one unit each, and a run
    leaves an orphan in stl_dl: the pack is filed without its picture, and
    once its archive is deleted only the filename stem says whose the
    picture was. The pairing is only cheap while both files are still
    sitting next to each other.

    **EVERY matching file joins, not the first**. This used to keep one file
    per unit per kind and leave the rest to rule 1 - so a real archive that
    arrived with both a `.gif` and a `.jpg` beside it kept the `.gif`,
    because `g` sorts before `j`, and the JPEG went into the orphan bag.
    Sorting by filename is still what makes the order deterministic; it is
    no longer what decides who is thrown away.

    Called once per kind, over `kinds` - which is `_sidecar_kinds`'
    answer from the files' own bytes, not from their names, so one unit
    can carry images AND videos and nothing can be claimed twice.

    `hand_placed` is the unit_ids an admin has already placed, in a pack set
    of the pre-check. Neither INFERENCE claims one of those: an admin's
    placement outranks the tool's reading of two filenames, and a picture a
    new pass pairs would otherwise leave the set it was placed in with one
    archive and nothing to join it, held for "A pack set must contain at
    least two packs." The exact pass still claims: it is a fact, and a file
    it matches never was an orphan anybody could place.
    """
    claimed: dict[str, list[Sidecar]] = {}
    for f in sorted(loose_files, key=lambda f: f.name):
        if kinds.get(f.name) != want:
            continue
        unit_stem = pack_stems.get(_stem_of(f.name).lower())
        if unit_stem is not None:
            claimed.setdefault(unit_stem, []).append(Sidecar(file=f, normalised=False))

    # Second pass: the same question asked through the naming chain,
    # for the files the exact comparison could not place.
    #
    # A `.7z.001` volume set's display name is its multipart base name,
    # which still carries the archive extension - `Emperor's Legacy -
    # Dragon_2.7z` against an image called `Emperor's Legacy -
    # Dragon_2.jpg`. One vendor did not even use a dot
    # (`..._Dragon_2_7z.001` beside `..._Dragon_2_.jpg`). The DESTINATION
    # name is right all along - naming rule 10 strips the format word -
    # so this is only ever the pairing looking at a rawer name than the
    # folder does.
    #
    # THE UNIQUENESS GATE IS THE WHOLE SAFETY ARGUMENT, and it is a gate
    # on the UNIT rather than on the file. An exact stem match is a fact
    # about two filenames; a normalised match is an inference, and an
    # inference with two possible answers should produce none. So a key
    # is only spent when exactly one unit carries it - never a
    # first-one-wins tiebreak, which is right for two spellings of one
    # name (above) and wrong for two different packs. How MANY files
    # share that key does not make the unit ambiguous, and they all
    # travel together anyway.
    spent = {c.file.name for sidecars in claimed.values() for c in sidecars}
    spent |= {f.name for f in loose_files if hand_placed and unit_id_of((f,)) in hand_placed}
    files_by_key: dict[str, list[SourceFile]] = {}
    for f in sorted(loose_files, key=lambda f: f.name):
        if kinds.get(f.name) != want or f.name in spent:
            continue
        files_by_key.setdefault(pack_key(_stem_of(f.name), marketing_db).key, []).append(f)

    # Only the stems units are KNOWN by, never the per-volume aliases: an
    # alias reaching this pass could put two spellings of one group on
    # one key and lose the uniqueness gate for a unit that has no rival.
    #
    # A unit that ALREADY has an exact match still competes here, because
    # a unit can hold several pictures. A second file normalising onto
    # two units is as likely to be the first unit's second picture as the
    # second unit's first, so it is refused and stays a visible orphan
    # instead of being attached to a guess.
    stems_by_key: dict[str, list[str]] = {}
    for stem in sorted(set(pack_stems.values())):
        stems_by_key.setdefault(pack_key(stem, marketing_db).key, []).append(stem)

    for key, files in sorted(files_by_key.items()):
        stems = stems_by_key.get(key, [])
        if len(stems) == 1:
            claimed.setdefault(stems[0], []).extend(
                Sidecar(file=f, normalised=True) for f in files
            )

    # Third pass: a unit's name, or one of its volumes', plus a short tag.
    # `Ironwood Miniatures October 2025.part1a.jpg` beside `….part1.jpg`
    # and the set's three volumes is a second picture, named by adding a
    # letter to the first's name. Neither pass above can place it, so
    # without this one it is an orphan and "Manual action required". The
    # volume aliases take part here, unlike in the normalised pass:
    # `part1a` is `part1` plus a letter, and the alias is what makes that
    # visible. The uniqueness gate is per unit, so a set's name and its
    # volume's both fitting is one answer, not two.
    #
    # A picture named after a loose MODEL file is left alone: it belongs
    # to that file's group (rule 6, step 5 below), which is a pack of its
    # own and the better claim - `Dragon 2.jpg` beside `Dragon 2.stl` is
    # that model's picture, not a second one of `Dragon.zip`.
    spent |= {c.file.name for sidecars in claimed.values() for c in sidecars}
    for f in sorted(loose_files, key=lambda f: f.name):
        if kinds.get(f.name) != want or f.name in spent:
            continue
        stem = _stem_of(f.name).lower()
        if stem in anchored:
            continue
        unit_stem = _tagged_unit(stem, pack_stems)
        if unit_stem is not None:
            claimed.setdefault(unit_stem, []).append(Sidecar(file=f, tagged=True))

    return claimed


def _sidecar_fields(
    images: dict[str, list[Sidecar]], videos: dict[str, list[Sidecar]], stem: str
) -> dict[str, object]:
    """The two cover keyword arguments for one unit, so the four places
    that build an IntakeUnit cannot disagree about how to unpack them."""
    return {
        "cover_images": tuple(images.get(stem, ())),
        "cover_videos": tuple(videos.get(stem, ())),
    }


def scan_stl_dl(
    root: Path,
    marketing_db: MarketingStringDB | None = None,
    *,
    hand_placed: frozenset[str] = frozenset(),
    placed: dict[str, str] | None = None,
    volume_sets: Mapping[str, str] | None = None,
    names_read: Mapping[str, tuple[str, str]] | None = None,
) -> list[IntakeUnit]:
    """`marketing_db` is only used to pair an image with the unit it
    belongs to (see _pair_sidecars). Defaults to the shipped
    database rather than to None-means-skip, so a caller that does not
    care still gets the real behaviour instead of quietly getting a
    weaker one; run_dry_run passes the user's override-aware copy.

    `hand_placed` is the unit_ids a person has placed in the pre-check,
    which no inferred pairing may take (see _pair_sidecars).

    `placed` is the "Cover of…" choices (planning/cover_choices.py):
    picture unit_id -> the unit_id of the download it belongs with. See
    _attach_placed.

    `volume_sets` is the pack sets (planning/pack_sets.py): unit_id ->
    set name, read for the RAR volumes the operator put in one set
    (_recover_volumes_put_in_a_set).

    `names_read` is what each download renamed because its name was not
    UTF-8 was called (planning/download_names.py), for its row's note. A
    name still not UTF-8 is passed over (_list_top_level).
    """
    marketing_db = load_default() if marketing_db is None else marketing_db
    files, dirs = _list_top_level(root, names_read or {})
    dir_names = {d.name for d in dirs}

    units: list[IntakeUnit] = []
    # The pictures and clips only their bytes name (step 5), whose box is
    # set to the download their name fits (_suggested_places).
    by_content: list[SourceFile] = []

    # Step 1: multipart grouping (consumes matched files): the sets the
    # names propose and the files do not deny, then the sets the names
    # hide and the headers prove.
    groups, consumed = group_volume_sets(files)
    _recover_header_confirmed_rar_volumes(groups, consumed, files)
    _recover_duplicate_named_rar_volumes(groups, consumed, files)
    _recover_volumes_put_in_a_set(groups, consumed, files, volume_sets or {})
    remaining = [f for f in files if f.name not in consumed]

    # Step 2: split remaining archive-extension files from loose files.
    single_archive_files: list[SourceFile] = []
    non_archive_loose: list[SourceFile] = []
    for f in remaining:
        if f.ext in ARCHIVE_EXTS:
            single_archive_files.append(f)
        else:
            non_archive_loose.append(f)

    # Any archive (grouped or single) whose basename collides with an
    # existing top-level directory is a duplicate-pair candidate, not a
    # standalone unit — determine this before emitting SINGLE_ARCHIVE /
    # MULTIPART_ARCHIVE_GROUP units so an archive is never counted twice.
    duplicate_group_bases = {base for (_conv, base) in groups if base in dir_names}
    duplicate_single_files = [f for f in single_archive_files if _stem_of(f.name) in dir_names]
    duplicate_single_stems = {_stem_of(f.name) for f in duplicate_single_files}

    # Step 2b: claim the same-stem image beside each pack-forming unit,
    # before rule 1 below can turn it into an orphan. Everything needed
    # is already known here: the multipart groups, the single archives
    # and the directory names.
    #
    # Multipart is keyed on multipart_display_name, NOT on base_name.
    # For DASH_DASH_NNN specifically the base name carries the real
    # archive extension - concat.py needs it, since the file it builds
    # must have an extension the extractor recognises - so pairing on
    # base_name would compare "Some Pack.zip" against "Some Pack" and
    # never match. It is a no-op for the other three conventions.
    pack_stems = {d.name.lower(): d.name.lower() for d in dirs}
    pack_stems |= {_stem_of(f.name).lower(): _stem_of(f.name).lower() for f in single_archive_files}
    pack_stems |= {
        multipart_display_name(base, conv, group).lower(): multipart_display_name(base, conv, group).lower()
        for (conv, base), group in groups.items()
    }
    # Then the per-volume aliases, in a second pass and with setdefault,
    # so a volume's stem can never displace a stem some unit is actually
    # known by - including its own group's, and including a different
    # unit that happens to be named like one of these volumes.
    for (conv, base), group in groups.items():
        display = multipart_display_name(base, conv, group).lower()
        for part in group.parts:
            pack_stems.setdefault(_stem_of(part.name).lower(), display)
    # What each candidate file actually IS, read once from its own bytes
    # before either pairing pass asks.
    kinds = _sidecar_kinds(non_archive_loose)
    # The stems a loose model file anchors a group on (step 5): a picture
    # named after one is that group's, never a tagged match for a unit.
    anchored = frozenset(_stem_of(f.name).lower() for f in non_archive_loose if f.ext in MODEL_EXTS)
    covers = _pair_sidecars(non_archive_loose, pack_stems, kinds, "image", marketing_db, anchored, hand_placed)
    videos = _pair_sidecars(non_archive_loose, pack_stems, kinds, "video", marketing_db, anchored, hand_placed)
    claimed = {
        c.file.name
        for sidecars in (*covers.values(), *videos.values())
        for c in sidecars
    }
    non_archive_loose = [f for f in non_archive_loose if f.name not in claimed]

    # Step 3: multipart groups that AREN'T duplicates become their own unit.
    for (_conv, base), group in sorted(groups.items(), key=lambda kv: kv[0][1]):
        if base in duplicate_group_bases:
            continue
        units.append(
            IntakeUnit(
                kind=IntakeKind.MULTIPART_ARCHIVE_GROUP,
                display_name=multipart_display_name(base, _conv, group),
                sources=group.parts,
                multipart=group,
                **_sidecar_fields(covers, videos, multipart_display_name(base, _conv, group).lower()),
                total_size_bytes=sum(p.size_bytes for p in group.parts),
            )
        )

    # Step 4: remaining single archives (not duplicates) become their own unit.
    for f in single_archive_files:
        if _stem_of(f.name) in duplicate_single_stems:
            continue
        units.append(
            IntakeUnit(
                kind=IntakeKind.SINGLE_ARCHIVE,
                display_name=_stem_of(f.name),
                sources=(f,),
                **_sidecar_fields(covers, videos, _stem_of(f.name).lower()),
                total_size_bytes=f.size_bytes,
            )
        )

    # Step 5: rule 6 stem grouping over remaining loose (non-archive) files.
    stem_groups: dict[str, list[SourceFile]] = {}
    for f in non_archive_loose:
        stem_groups.setdefault(_stem_of(f.name).lower(), []).append(f)

    for _stem_lower, group_files in sorted(stem_groups.items()):
        has_anchor = any(f.ext in MODEL_EXTS for f in group_files)
        group_files_sorted = tuple(sorted(group_files, key=lambda f: f.name))
        if has_anchor:
            # Anchor's own (non-lowercased) stem is used as the display name;
            # prefer the first model-format file's stem for stability.
            anchor = next(f for f in group_files_sorted if f.ext in MODEL_EXTS)
            units.append(
                IntakeUnit(
                    kind=IntakeKind.LOOSE_FILE_GROUP,
                    display_name=_stem_of(anchor.name),
                    sources=group_files_sorted,
                    total_size_bytes=sum(f.size_bytes for f in group_files_sorted),
                )
            )
        else:
            # No model-format anchor in this stem group -> every file in it
            # is an orphan (rule 1), one unit each: a picture or clip, by
            # its name or by its bytes, or an Unrecognized item.
            for f in group_files_sorted:
                f = _picture_by_content(f)
                if f.named_by:
                    by_content.append(f)
                units.append(
                    IntakeUnit(
                        kind=IntakeKind.ORPHAN,
                        display_name=f.name,
                        sources=(f,),
                        total_size_bytes=f.size_bytes,
                    )
                )

    # Step 6: top-level directories -> duplicate pairs or loose directories.
    for d in dirs:
        matching_group_sources: tuple[SourceFile, ...] = ()
        for (_conv, base), group in groups.items():
            if base == d.name:
                matching_group_sources = group.parts
                break
        matching_single_sources = tuple(f for f in duplicate_single_files if _stem_of(f.name) == d.name)

        if matching_group_sources or matching_single_sources:
            sources = (d,) + matching_single_sources + matching_group_sources
            units.append(
                IntakeUnit(
                    kind=IntakeKind.DUPLICATE_PAIR,
                    display_name=d.name,
                    sources=sources,
                    **_sidecar_fields(covers, videos, d.name.lower()),
                    total_size_bytes=sum(s.size_bytes for s in sources),
                )
            )
        else:
            units.append(
                IntakeUnit(
                    kind=IntakeKind.LOOSE_DIRECTORY,
                    display_name=d.name,
                    sources=(d,),
                    **_sidecar_fields(covers, videos, d.name.lower()),
                    total_size_bytes=d.contents[1] if d.contents is not None else 0,
                )
            )

    placed = placed or {}
    suggested = _suggested_places(
        by_content, pack_stems, marketing_db, anchored, units, frozenset(placed) | hand_placed
    )
    chosen = {picture: target for picture, target in placed.items() if target}
    return _attach_placed(units, chosen | suggested, kinds, suggested=frozenset(suggested))


def _suggested_places(
    pictures: list[SourceFile],
    pack_stems: dict[str, str],
    marketing_db: MarketingStringDB,
    anchored: frozenset[str],
    units: list[IntakeUnit],
    chosen: frozenset[str],
) -> dict[str, str]:
    """{picture unit_id: the unit_id of the download its name fits} for
    each picture or clip only its bytes name (_picture_by_content):
    `Ravenfell Miniatures August 2026.part1_6`, a JPEG saved without
    `.jpg` beside the archive's three volumes, was a lone picture *named
    after no download here*, while its six `.jpg` siblings were paired by
    name.

    Asked by the three passes a `.jpg` goes through (_pair_sidecars), so
    it fits exactly one download or none. Not paired as its siblings are
    but put in the place a "Cover of…" choice puts a picture, marked
    `suggested`: its name says no picture, and it could be anybody's
    misnamed download, so the admin sees the match and can move it or
    take it back. None for a picture `chosen` names - in a pack set, or
    with a choice of its own, a choice to leave it included."""
    known: dict[str, str | None] = {}
    for unit in units:
        if unit.kind in (IntakeKind.ORPHAN, IntakeKind.LOOSE_FILE_GROUP):
            continue
        key = unit.display_name.lower()
        # Two downloads one name in different case is no single answer.
        known[key] = None if key in known else unit.unit_id
    places: dict[str, str] = {}
    for f in pictures:
        picture = unit_id_of((f,))
        kind = sidecar_kind(f)
        if picture in chosen or kind not in ("image", "video"):
            continue
        fits = _pair_sidecars([f], pack_stems, {f.name: kind}, kind, marketing_db, anchored)
        target = known.get(next(iter(fits))) if len(fits) == 1 else None
        if target is not None:
            places[picture] = target
    return places


def _attach_placed(
    units: list[IntakeUnit],
    placed: dict[str, str],
    kinds: dict[str, str],
    *,
    suggested: frozenset[str] = frozenset(),
) -> list[IntakeUnit]:
    """Every picture the operator said belongs with a download, moved from
    its own ORPHAN unit onto that download - as a sidecar, `by_hand`, after
    the ones that arrived beside it. And each the scan put there by its
    name (`suggested`, _suggested_places), the same way, marked `suggested`
    instead.

    A sidecar rather than anything new, deliberately: the run already
    carries every picture of a unit into its pack after compaction, renamed
    to the pack, and deletes the source (architecture.md, "Pack covers"),
    so a placed picture is handled by the most-run path the pipeline has.
    The download's name, category and set stay its own, and its unit_id
    does not move - that hashes `sources`, which a sidecar is not.

    A choice applies only while both ends are in this scan, the picture is
    still an orphan picture or video, and the other end becomes a pack. A
    choice that fails any of those is left alone and the picture stays an
    orphan, where the operator sees it again.
    """
    if not placed:
        return units
    by_id = {u.unit_id: u for u in units}
    moving: dict[str, list[tuple[str, Sidecar]]] = {}
    gone: set[str] = set()
    for unit in units:
        target = by_id.get(placed.get(unit.unit_id, ""))
        if unit.kind is not IntakeKind.ORPHAN or len(unit.sources) != 1 or target is None:
            continue
        if target.kind is IntakeKind.ORPHAN:
            continue
        # The pairing's own reading, or, for a picture only its bytes
        # name (_picture_by_content), which the pairing never read.
        kind = kinds.get(unit.sources[0].name) or sidecar_kind(unit.sources[0])
        if kind not in ("image", "video"):
            continue
        matched = unit.unit_id in suggested
        sidecar = Sidecar(file=unit.sources[0], by_hand=not matched, suggested=matched)
        moving.setdefault(target.unit_id, []).append((kind, sidecar))
        gone.add(unit.unit_id)
    out = []
    for unit in units:
        if unit.unit_id in gone:
            continue
        extra = moving.get(unit.unit_id)
        if extra:
            unit = dataclasses.replace(
                unit,
                cover_images=(*unit.cover_images, *(s for kind, s in extra if kind == "image")),
                cover_videos=(*unit.cover_videos, *(s for kind, s in extra if kind == "video")),
            )
        out.append(unit)
    return out
