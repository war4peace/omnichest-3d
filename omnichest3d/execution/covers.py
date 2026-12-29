"""A pack's own image: finding it, rendering it, backfilling it, and
letting an admin overrule the choice (architecture.md, "Pack covers").

A pack has no image of its own by default - the card borrows one of its
models' thumbnails, which was always a placeholder. The real image
usually already exists: it was downloaded beside the archive (and copied
into the pack by discovery/scanner.py and execution/runner.py), or it
shipped inside the pack in the first place. Either way it ends up
somewhere under the pack, so there is ONE rule set for reading it back,
first match wins:

  1. `named`       - a PACK ROOT image whose name matches the pack's,
                     compared through planning/destination.py's own
                     naming chain;
  2. `only_image`  - the pack root holds exactly one image;
  3. `first_image` - the pack root holds several, so: the first in human
                     alphabetical order;
  4. `deep_image`  - the pack root holds none, so: the SHALLOWEST image
                     below it, preferring one named after the pack, and
                     never one inside `_img_`;
  5. nothing       - no image anywhere, and the WebUI keeps borrowing a
                     model thumbnail exactly as it does now.

`admin` outranks all five. library_db.set_pack_cover refuses to let an
automatic rule overwrite one and detect_cover refuses to delete one, so
a person's choice survives every subsequent reconcile. Rules 3 and 4
exist BECAUSE that picker exists: an arbitrary-but-plausible cover
someone can replace in two clicks beats a borrowed model thumbnail
nobody can replace at all, which is the trade this file used to make in
the other direction.

Every part of that is measured rather than assumed, read-only:

  * `Puzzles_Props` (107 pack folders): 101 match by name exactly, 2
    more only after normalization (`rune-stones.jpg` for `Rune-Stones`),
    4 not at all - each a typo in the source data. 96%.
  * The 11,767-pack library under `Models/`: 5,224 packs hold exactly
    one root image and 2,322 hold several. Of the 4,221 with an empty
    root, 1,527 have an image within two levels and 2,694 have none at
    all.
  * One library of 246 packs: 13 `named`, 54 `only_image`, 25
    `first_image`, 52 `deep_image`, 50 of them swept as shared bytes
    - 94 packs with a cover, where rules 1 and 2 alone gave 21.

RULE 4 MUST SKIP `_img_`. That folder is OUR OWN output - the full-size
previews execution/thumbnailing.py writes into the pack. In one library,
80 of the 154 packs with an empty root have their shallowest image
there, so a recursive rule that does not exclude it picks
`_img_/Base.jpg` and calls that the cover: a model thumbnail, chosen
arbitrarily, served through the cover path - strictly worse than the
fallback it replaces. Excluding it is what turns 154 candidate packs
into the 52 real ones.

A ROOT IMAGE ALWAYS BEATS A DEEPER ONE. Puzzles_Props keeps 194 images
in `cards/` subfolders, some named `Herbalists Goblet A.jpg`. A search
that treated depth as one tiebreak among several picks a playing card
over the hero shot; rule 4 only ever runs when the root holds nothing.

"ALPHABETICAL" IS NOT `sorted()`. Over those 2,322 multi-image packs,
raw ASCII order disagrees with case-insensitive order on 61 of them, and
case-insensitive disagrees with digit-aware order on 98 more
(`img10.jpg` sorts before `img2.jpg`). human_sort_key is the one
ordering every rule in this file uses.

RULES 2-4 NEED THE SWEEP. 46 packs of one library's 246 contain the same
byte-identical `logo.jpeg` - a vendor logo - so rule 2 alone would make
one company's logo the cover of 46 unrelated packs, and rules 3 and 4
reach 4 more shared images. That is what `source_sha1` and
shared_cover_sha1s are for. Rule 1 is exempt: two packs can share one
photograph deliberately.

The rule is applied BEFORE a row is written, by the caller that holds
every candidate at once - see reconcile. Writing first and deleting
after reaches the same end state and churns; it wrote and removed the
same 50 rows on every pass. library_db.delete_duplicate_automatic_covers
is the after-the-fact form, kept for the callers that only ever hold one
pack.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from PIL import Image, ImageOps, UnidentifiedImageError

from omnichest3d import access_problems, library_db, library_permissions, previews_folder, settings
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.constants import (
    COVER_IMAGE_EXTS,
    IMG_FOLDER_NAME,
    THUMBNAIL_SIZE_PX,
    VIDEO_SIDECAR_EXTS,
)
from omnichest3d.execution.giving_way import ALONE, Way
from omnichest3d.macos_metadata import is_macos_metadata_name, is_macos_metadata_path
from omnichest3d.naming.marketing_strings import MarketingStringDB
from omnichest3d.naming.sanitize import pack_key
from omnichest3d.paths import ensure_within
from omnichest3d.priority import background_priority
from omnichest3d.rendering import encode, file_kind
from omnichest3d.rendering.result import SkipReason, describe_skip
from omnichest3d.rendering.video_poster import PosterUnavailable, render_poster

logger = logging.getLogger(__name__)

COVER_SOURCE_NAMED = "named"
COVER_SOURCE_ONLY_IMAGE = "only_image"
COVER_SOURCE_FIRST_IMAGE = "first_image"
COVER_SOURCE_DEEP_IMAGE = "deep_image"
COVER_SOURCE_VIDEO = "video"
COVER_SOURCE_ADMIN = "admin"

# The two sources the vendor-logo sweep does not touch. A shared image
# can be a correct cover for two packs when something said so
# deliberately: `TheGreatWar_… Supported files.jpg` and `… Unsupported
# files.jpg` are the same photograph beside two archives that really are
# two packs.
#
# Defined here and PASSED to library_db.delete_duplicate_automatic_covers
# rather than repeated as a string literal inside its SQL. The rule has
# to be one rule: a source added to this set while the SQL kept its own
# list would be swept by one path and exempted by the other, and the
# symptom would be a cover that appears and disappears depending on which
# code last ran.
# `video` is exempt for exactly the reason `named` is: it is a NAME
# match, not an arbitrary pick, so two packs sharing one is two packs
# that were each named after it. In practice the sweep would never have
# anything to do here anyway - a vendor advert reused across packs is
# named after the advert, so it never matches a pack name in the first
# place.
SWEEP_EXEMPT_SOURCES = frozenset({COVER_SOURCE_NAMED, COVER_SOURCE_VIDEO, COVER_SOURCE_ADMIN})

# How many pixels a picture may hold is rendering/encode.py's MOST_PIXELS,
# set for every process there: a cover larger fails as a reported reason,
# not as an exception with a number nobody chose. The largest pack-root
# image measured in the real library is 42 MB.


@dataclass(frozen=True)
class CoverCandidate:
    # For a 'video' candidate this is the POSTER - an image, like every
    # other candidate's - and video_path names the file it came from.
    # Keeping relative_path an image is what lets the render, the two
    # cover endpoints and the card grid stay unaware that videos exist.
    relative_path: str
    source: str
    # The sha1 of the SOURCE: the video for a 'video' candidate, not the
    # poster we generated from it. The sweep asks "did two packs get the
    # same vendor file?", which is a question about the source, and
    # hashing our own output would let a re-render answer it differently.
    sha1: str
    video_path: str | None = None
    # The pack's video, on a picture chosen over it because the Settings
    # page prefers pictures: the cover the pack keeps if the vendor-logo
    # rule takes the picture away. Without it, turning the preference
    # off left a pack whose only picture was the shared `logo.jpeg` with
    # no cover at all - 3 of 13 packs with a video.
    fallback: CoverCandidate | None = None


@dataclass(frozen=True)
class CoverRender:
    image: bytes | None = None
    reason: SkipReason | None = None
    detail: str = ""

    def describe(self) -> str:
        return describe_skip(self.reason, self.detail)


def normalised_for_match(name: str, marketing_db: MarketingStringDB) -> str:
    """The pack-naming chain, applied to an image's stem so it can be
    compared with a folder name that has already been through it.

    Deliberately the same calls in the same order as
    planning/destination.py's resolve_destination rather than a private
    approximation: an image is named after its pack by the same people
    and the same tools that named the archive, so it carries the same
    junk - `DemonwraithScyth @Plasttt3d.jpeg`, `1949 Reed F-1 … 👊.jpg`,
    `17_Daughter of Hatred.jpg`. Measured, normalizing finds 53 covers
    the raw comparison misses in the big library and 10 in the live one.

    Lowercased, which resolve_destination does not do - a folder name is
    a name to display, this is only ever a join key.
    """
    return pack_key(name, marketing_db).key


_DIGIT_RUN = re.compile(r"(\d+)")


def human_sort_key(name: str) -> tuple:
    """Alphabetical the way a person means it: case-insensitive, and
    digit runs compared as numbers.

    `sorted()` is not this, and the difference is measured rather than
    theoretical. Over the 2,322 packs of the 11,767-pack library whose
    root holds several images, plain ASCII order picks a different image
    from case-insensitive order in 61 of them - uppercase sorts before
    every lowercase letter - and case-insensitive order picks a
    different one from this in 98 more, because `img10.jpg` sorts
    before `img2.jpg` character by character.

    Every element is a 3-tuple of the same shape so a digit run never
    has to compare against text (Python would raise), and the raw name
    rides along as the final tiebreak so two images differing only in
    case still have ONE deterministic order rather than dictionary
    order.
    """
    parts = _DIGIT_RUN.split(name)
    key = tuple((1, int(part), "") if index % 2 else (0, 0, part.lower()) for index, part in enumerate(parts))
    return (key, name)


def _pack_images(
    manifest_entries: Iterable[tuple[str, int]],
    original_images: Collection[str] = (),
    exclude: Collection[str] = (),
) -> tuple[list[str], list[tuple[int, str]]]:
    """(root images, deeper images with their depth) - from the walk the
    caller already did, both in human alphabetical order.

    Takes PackScan.manifest_entries rather than listing the directory
    again: reconcile already holds every file in the pack with its
    relative path, and a root-level file is exactly one with no "/" in
    that path. This is why cover detection costs reconcile no extra
    filesystem I/O at all - the one read it does add is hashing the
    single file it settles on.

    `_img_` is excluded from the deep list and NOT from the root list,
    because it can only ever appear as a directory: it holds the
    full-size previews thumbnailing.py renders, so an image inside it is
    a model thumbnail wearing a cover's clothes. macOS metadata goes for
    the reason it always does - `__MACOSX/` mirrors the real tree file
    for file, so every image in the pack appears there a second time.

    `original_images` are the `_img_` files the ARCHIVE carried in
    (library_db.pack_original_images), and those are not the tool's
    renders - they are the author's pictures, so they are considered
    like any image at their depth. A pack whose only pictures are in the
    `_img_` folder it shipped with used to get the tool's model render
    on its card instead of the author's artwork.
    """
    root: list[str] = []
    deep: list[tuple[int, str]] = []
    for relative_path, _size in manifest_entries:
        if is_macos_metadata_path(relative_path):
            continue
        parts = relative_path.split("/")
        name = parts[-1]
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext not in COVER_IMAGE_EXTS or relative_path in exclude:
            continue
        if len(parts) == 1:
            root.append(relative_path)
        elif not previews_folder.is_tool_picture(relative_path, original_images):
            deep.append((len(parts) - 1, relative_path))
    return (
        sorted(root, key=human_sort_key),
        sorted(deep, key=lambda entry: (entry[0], human_sort_key(entry[1]))),
    )


def _pack_root_videos(manifest_entries: Iterable[tuple[str, int]]) -> list[str]:
    """The pack ROOT's videos, in human alphabetical order.

    Root only, and that restriction IS the rule rather than an
    optimisation. Measured over one library of 11,768 packs: 1,324 video
    files in 143 packs, and they are turntables, assembly guides, vendor
    adverts and one pack carrying a 74-video ZBrush course. A recursive
    search would put a tutorial's title card on 143 packs - the same
    mistake rule 4 already had to be taught to avoid with its `_img_`
    exclusion. Only 20 of those 1,324 sit at a pack root, and the name
    test below rejects every one of them.
    """
    root: list[str] = []
    for relative_path, _size in manifest_entries:
        if is_macos_metadata_path(relative_path) or "/" in relative_path:
            continue
        ext = relative_path.rsplit(".", 1)[-1].lower() if "." in relative_path else ""
        if ext in VIDEO_SIDECAR_EXTS:
            root.append(relative_path)
    return sorted(root, key=human_sort_key)


def _named_after_the_pack(
    paths: Sequence[str], pack_name: str, marketing_db: MarketingStringDB
) -> list[str]:
    """Those whose FILE STEM is the pack's name - exactly first, then
    through the naming chain. The basename, not the relative path, so
    this reads a deep candidate the same way it reads a root one.
    """
    stems = [(path, path.rsplit("/", 1)[-1].rsplit(".", 1)[0]) for path in paths]
    exact = [path for path, stem in stems if stem == pack_name]
    if exact:
        return exact
    target = normalised_for_match(pack_name, marketing_db)
    return [path for path, stem in stems if normalised_for_match(stem, marketing_db) == target]


def indexed_pack_images(conn: sqlite3.Connection, pack_id: int) -> list[str]:
    """Every image in the pack a person could choose as its cover, in
    the order the rules themselves consider them: the pack root first,
    then by depth, alphabetically within each - read from the content
    index (`pack_files`), which holds every file of the pack.

    The index and not the folder: the picker used to walk the pack on the
    share each time it opened, and one library's `_Warhammer` - 63,676
    files in 6,496 folders - took 55 s to offer 500 of its 18,737 images.
    From the index it is a third of a second on a copy of the live
    database. The ordering and the exclusions come from _pack_images all
    the same, so the list a person picks from cannot drift from the list
    the rules consider. The index holds no `_img_` render of the tool's
    own, only what the archive carried into one (pack_original_images),
    and those are the author's pictures.

    What the last reading found: an image put in the pack by hand since
    is listed once a reading has seen it, as the pack page lists models.
    """
    entries = ((relative_path, 0) for relative_path in library_db.pack_file_paths(conn, pack_id))
    root, deep = _pack_images(entries, library_db.pack_original_images(conn, pack_id))
    return root + [path for _depth, path in deep]


def list_pack_images(pack_dir: Path, original_images: Collection[str] = ()) -> list[str]:
    """indexed_pack_images for a pack the content index has not finished
    yet (`files_indexed_at` unset), by walking its folder - the one case
    the picker still pays for the walk.

    Its own walk rather than PackScan, because the picker wants names
    and nothing else - scan_pack stats every file for sizes this never
    reads. `_img_` is excluded for the reason rule 4 excludes it, except
    for `original_images`: the tool's renders are offered beside the
    images as model previews (model_previews), not among them.
    """
    root, deep = _pack_images(_walked(pack_dir), original_images)
    return root + [path for _depth, path in deep]


def _walked(pack_dir: Path) -> list[tuple[str, int]]:
    """Every file of the pack by its relative path, as manifest entries
    with no size: the picker's walk of a pack the index has not read."""
    entries: list[tuple[str, int]] = []
    for dirpath, dirnames, filenames in os.walk(pack_dir):
        base = Path(dirpath)
        # Pruned rather than filtered afterwards: `__MACOSX/` mirrors the
        # real tree file for file, so descending it doubles the walk for
        # nothing.
        dirnames[:] = [name for name in dirnames if not is_macos_metadata_name(name)]
        for name in filenames:
            entries.append(((base / name).relative_to(pack_dir).as_posix(), 0))
    return entries


def _pack_videos(manifest_entries: Iterable[tuple[str, int]]) -> list[str]:
    """Every video in the pack, for a person to choose from: the root
    first, then by depth, in human alphabetical order within each, as the
    images are offered.

    Every depth, where the automatic rule takes the root's alone
    (_pack_root_videos): that rule guesses, and a tutorial's title card
    is what a guess at any depth would find. A person looks at the frame
    and chooses, so the turntable in `Renders/` is offered too."""
    found = [
        relative_path
        for relative_path, _size in manifest_entries
        if not is_macos_metadata_path(relative_path) and is_video_name(relative_path)
    ]
    return sorted(found, key=lambda path: (path.count("/"), human_sort_key(path)))


def is_video_name(relative_path: str) -> bool:
    """Whether a file's extension is one of the videos a cover is made
    from (constants.VIDEO_SIDECAR_EXTS)."""
    name = relative_path.rsplit("/", 1)[-1]
    return "." in name and name.rsplit(".", 1)[-1].lower() in VIDEO_SIDECAR_EXTS


def indexed_pack_videos(conn: sqlite3.Connection, pack_id: int) -> list[str]:
    """The pack's videos a person could choose as its cover, from the
    content index as indexed_pack_images reads its images."""
    return _pack_videos((relative_path, 0) for relative_path in library_db.pack_file_paths(conn, pack_id))


def list_pack_videos(pack_dir: Path) -> list[str]:
    """indexed_pack_videos for a pack the index has not read, by walking
    its folder, as list_pack_images does."""
    return _pack_videos(_walked(pack_dir))


@dataclass(frozen=True)
class ModelPreview:
    """One model's render, offered to the picker as a cover candidate."""

    model_id: int
    #: The model's own path in the pack, which is what names the tile.
    model_path: str
    #: Its full-size preview without the suffix, `<folder>/_img_/<stem>`:
    #: `.jpg`, or `.png` for one written by an old version - or
    #: `<folder>/_img_/<name>` for one named by the model's whole file
    #: name.
    preview_stem: str
    #: When its thumbnail was drawn, for the tile's address.
    drawn_at: str | None = None


def model_previews(conn: sqlite3.Connection, pack_id: int) -> list[ModelPreview]:
    """The pack's own model renders, offered to the picker as cover
    candidates - the counterpart to indexed_pack_images above.

    A DELIBERATE inversion of the rule right beside it. `_img_` is
    excluded from automatic detection because a model render chosen by
    filename is the fallback wearing the cover's clothes; but when a
    person is choosing, those renders are exactly the candidates they
    want for a pack that holds no photograph at all - 102 packs of one
    library's 246. `martillo` is such a pack: three models, no images,
    and no way to say which of the three should represent it.

    From the models that have a thumbnail, not from the `_img_` folders:
    a render is written beside its thumbnail, so the database already
    knows which models have one, and finding the folders meant walking
    the whole pack. Measured: each of one library's 23,259 thumbnails has
    its preview on disk, and of 40 packs sampled, none without a
    thumbnail has an `_img_` folder, where 9 of the 20 with some do.
    Which suffix a preview has is not recorded - 10,026 of those 23,259
    are still `.png` - so a tile is the stored thumbnail, and the file is
    found only when someone looks closer or picks it.

    A model whose preview is the author's picture an archive carried in
    (pack_original_images) is left out: that picture is among the images
    already. Two models of one stem in one folder each have a preview of
    their own, and are offered a tile each; two that still share one -
    drawn before, and not yet given it by the thumbnail backfill
    (execution/shared_previews.py) - are offered it once. Ordered by
    depth, then human alphabetical order.
    """
    originals = library_db.pack_original_images(conn, pack_id)
    previews: dict[str, ModelPreview] = {}
    rows = sorted(
        library_db.thumbnailed_models(conn, pack_id),
        key=lambda row: (row["relative_path"].count("/"), human_sort_key(row["relative_path"])),
    )
    for row in rows:
        by_name = row["preview_by_name"]
        stem = previews_folder.preview_stem(row["relative_path"], by_name)
        if stem in previews or any(
            p in originals for p in previews_folder.previews_of(row["relative_path"], by_name)
        ):
            continue
        previews[stem] = ModelPreview(row["id"], row["relative_path"], stem, row["generated_at"])
    return list(previews.values())


def sha1_of(path: Path) -> str:
    digest = hashlib.sha1()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _named_root_video(
    manifest_entries: Iterable[tuple[str, int]],
    pack_name: str,
    marketing_db: MarketingStringDB,
    also: Collection[str] = (),
) -> str | None:
    """The pack's own video, or None. A root video whose stem is the
    pack's name, through the same chain that names the folder.

    The name test is what separates a download sidecar from everything
    else a vendor ships. A sidecar is named after the archive it arrived
    with, so it matches; a turntable or a tutorial is named after what
    it IS, so it does not. Run against the 20 root-level videos in one
    library, this returned None for all 20 - `Markova 2 Tank 124`
    against `How to Assemble - GAMBREL`, `Joanna Alter` against
    `Turntable`, `Leatherfoot` against `Help`.
    """
    videos = sorted(set(_pack_root_videos(manifest_entries)) | set(also), key=human_sort_key)
    named = _named_after_the_pack(videos, pack_name, marketing_db) if videos else []
    return named[0] if named else None


def _root_files_that_lie_about_being_stills(
    pack_dir: Path, manifest_entries: Iterable[tuple[str, int]]
) -> frozenset[str]:
    """Root-level files carrying an image extension whose bytes say they
    are a clip.

    A SAFETY NET, not the mechanism. A pack this tool ran itself never
    needs it: execution/runner.py gives every sidecar its true extension
    on the way in, so the file that arrived as `Pack.gif` is sitting
    here as `Pack.mp4` and every rule below reads it correctly without
    opening it. What this catches is a pack reconcile ADOPTED from disk
    - one a person filed by hand, or one that predates the rename - where
    a mislabelled file would otherwise be chosen as an image cover and
    then fail to render, leaving the pack with no cover at all.

    Narrow on purpose, and the narrowness is a cost decision. Only
    `file_kind.AMBIGUOUS_EXTS` is opened, which is `gif` and nothing
    else: one library holds 153 `.gif` files against 120,062 `.jpg`, so
    this is 153 sixteen-byte reads across a full reconcile rather than
    122,000. Root level only, for the same reason the video rule is root
    level - a clip three folders down is a tutorial, not a cover.
    """
    lying: set[str] = set()
    for relative_path, _size in manifest_entries:
        if "/" in relative_path or is_macos_metadata_path(relative_path):
            continue
        ext = relative_path.rsplit(".", 1)[-1].lower() if "." in relative_path else ""
        if ext not in file_kind.AMBIGUOUS_EXTS:
            continue
        if file_kind.sniff(pack_dir / relative_path, conclusive_only=True) in file_kind.VIDEO_KINDS:
            lying.add(relative_path)
    return frozenset(lying)


def find_cover(
    pack_dir: Path,
    pack_name: str,
    manifest_entries: Iterable[tuple[str, int]],
    marketing_db: MarketingStringDB,
    prefer_video: bool = True,
    original_images: Collection[str] = (),
) -> CoverCandidate | None:
    """The first rule that fires, or None. Reads exactly one file, and
    only when there is something to read (to hash the winner).

    Order: `admin` (enforced by library_db.set_pack_cover, not here),
    then the pack's own VIDEO, then the four image rules. A moving
    turntable shows more than a still. `admin` stays above it because a
    stored default and an explicit choice are different kinds of
    statement.

    `prefer_video` is that default, and the Settings page can turn it
    off (settings.PREFER_VIDEO_COVER; the caller reads it). False drops
    the video rule BELOW the image rules rather than removing it, so a
    pack whose only sidecar is a video still gets a cover either way -
    and a picture chosen over a video carries the video as its
    `fallback`, for when the vendor-logo rule takes the picture away.

    Reordering cost nothing when it was introduced, and the measurement
    is why: the video rule fires on 0 of the 11,768 packs, so a rule
    that never fires can sit anywhere in the chain without moving a
    single existing cover.

    The root is settled COMPLETELY before the deep rule is considered -
    `elif`, not a combined ordering. A pack with any image beside it has
    said where its cover is; `cards/`, `textures/` and `_img_` are only
    ever reached by a pack whose root says nothing at all.

    Returns None rather than raising if the file has vanished between
    the walk and the hash - a pack being edited underneath a reconcile
    pass is ordinary, and the next pass picks it up.
    """
    manifest_entries = list(manifest_entries)
    # Asked of the bytes before either rule set sees the names, so a
    # mislabelled file is a clip to BOTH of them rather than a video to
    # one and an image to the other.
    lying = _root_files_that_lie_about_being_stills(pack_dir, manifest_entries)
    video = _named_root_video(manifest_entries, pack_name, marketing_db, also=lying)
    if video is not None and prefer_video:
        return _video_candidate(pack_dir, video)

    root_images, deep_images = _pack_images(manifest_entries, original_images, exclude=lying)

    if root_images:
        named = _named_after_the_pack(root_images, pack_name, marketing_db)
        if named:
            chosen, source = named[0], COVER_SOURCE_NAMED
        elif len(root_images) == 1:
            chosen, source = root_images[0], COVER_SOURCE_ONLY_IMAGE
        else:
            chosen, source = root_images[0], COVER_SOURCE_FIRST_IMAGE
    elif deep_images:
        # Shallowest wins outright, and the name only breaks ties WITHIN
        # that depth: a promo shot in `Renders/` is a better cover than a
        # pack-named image three folders down beside the STLs, which is
        # usually a per-model render rather than the hero image.
        shallowest = deep_images[0][0]
        here = [path for depth, path in deep_images if depth == shallowest]
        named = _named_after_the_pack(here, pack_name, marketing_db)
        chosen, source = (named or here)[0], COVER_SOURCE_DEEP_IMAGE
    elif video is not None:
        # prefer_video is False and the pack holds no image at all, so
        # the video is still the only thing here that can be a cover.
        # Turning the preference off should reorder the rules, not throw
        # one away.
        return _video_candidate(pack_dir, video)
    else:
        return None

    try:
        digest = sha1_of(pack_dir / chosen)
    except OSError:
        return None
    # Only reached with a video when the preference is off: the video
    # waits behind the picture instead of being thrown away.
    fallback = _video_candidate(pack_dir, video) if video is not None else None
    return CoverCandidate(relative_path=chosen, source=source, sha1=digest, fallback=fallback)


def _video_candidate(pack_dir: Path, video_relative_path: str) -> CoverCandidate | None:
    try:
        digest = sha1_of(pack_dir / video_relative_path)
    except OSError:
        return None
    return CoverCandidate(
        relative_path=previews_folder.poster_of(video_relative_path),
        source=COVER_SOURCE_VIDEO,
        sha1=digest,
        video_path=video_relative_path,
    )


def render_cover_thumbnail(path: Path, size_px: int = THUMBNAIL_SIZE_PX) -> CoverRender:
    """The pack-root image, downsampled to a JPEG for the card grid.

    JPEG, where model thumbnails are PNG, and the difference is measured
    rather than stylistic: a cover is a PHOTOGRAPH, which is what JPEG
    is for, while a rendered mesh is flat colour on a flat background,
    which is what PNG is for. Over the 21 real covers found in one
    library, PNG averages 67.7 kB and JPEG q85 averages 12.3 kB -
    **5.5x**. These live in the database as BLOBs, and the target
    library is 11,767 packs, so that is the difference between ~816 MB
    and ~149 MB of thumbnails in a SQLite file.

    Aspect ratio is PRESERVED rather than squared off, because
    `.pack-thumb` in style.css is already `aspect-ratio: 1/1;
    object-fit: contain` - letterboxing here as well would bake grey
    bars into the stored bytes and then letterbox those.

    Three conversions that are not optional against real data:
    exif_transpose, because a phone photo carries its rotation in EXIF
    and Pillow does not apply it; _flattened, because JPEG cannot hold
    an alpha channel; and load-before-close, implied by using the
    context manager around the whole render.
    """
    try:
        with Image.open(path) as image:
            buf = _cover_bytes(image, size_px)
    except UnidentifiedImageError:
        return CoverRender(reason=SkipReason.NOT_AN_IMAGE, detail=f"{path.suffix.lower()} is not an image")
    except Image.DecompressionBombError as e:
        return CoverRender(reason=SkipReason.RENDER_ERROR, detail=f"image too large: {e}")
    except OSError as e:
        return CoverRender(reason=SkipReason.UNREADABLE, detail=str(e))
    except Exception as e:  # noqa: BLE001 - one bad image must not stop a library-wide pass
        return CoverRender(reason=SkipReason.RENDER_ERROR, detail=f"{type(e).__name__}: {e}")
    return CoverRender(image=buf)


def video_frame_thumbnail(path: Path, size_px: int = THUMBNAIL_SIZE_PX) -> CoverRender:
    """A frame of a video, downsampled as a picture is: the picker's tile
    for a video it offers. The frame a video cover's poster would be
    (rendering/video_poster.py), made in memory and never written -
    nothing has been chosen yet."""
    try:
        image = render_poster(path)
    except PosterUnavailable as e:
        return CoverRender(reason=SkipReason.UNREADABLE, detail=f"no frame could be read from it: {e}")
    except OSError as e:
        return CoverRender(reason=SkipReason.UNREADABLE, detail=str(e))
    return CoverRender(image=_cover_bytes(image, size_px))


def draw_video_cover(pack_dir: Path, video_relative_path: str) -> tuple[str, CoverRender]:
    """A video chosen as the pack's cover by hand: its poster frame drawn
    again and written beside it in `_img_`, as an automatic video cover's
    is, and the card's thumbnail made from it. Returns the poster's path
    in the pack and the thumbnail.

    Drawn again, never taken from a poster already on disk: that one may
    be from an earlier file of the same name, and the person chose the
    frame they were shown. A share that cannot be written still gets its
    thumbnail, from the frame in memory (_ensure_poster)."""
    poster = previews_folder.poster_of(video_relative_path)
    drawn = _ensure_poster(pack_dir, video_relative_path, poster, again=True)
    if drawn is False:
        return poster, CoverRender(reason=SkipReason.UNREADABLE, detail="no frame could be read from it")
    if drawn is True:
        return poster, render_cover_thumbnail(pack_dir / poster)
    return poster, CoverRender(image=_cover_bytes(drawn))


def _cover_bytes(image: Image.Image, size_px: int = THUMBNAIL_SIZE_PX) -> bytes:
    image = ImageOps.exif_transpose(image)
    image = _flattened(image)
    image.thumbnail((size_px, size_px), Image.LANCZOS)
    return _jpeg_bytes(image)


def _flattened(image: Image.Image) -> Image.Image:
    """RGB, with any transparency composited onto white rather than
    dropped.

    **This changes no pixels on today's real data, and is here anyway.**
    Measured over 600 real covers from the 11,767-pack library: 10 carry
    an alpha channel and NONE of them actually use it - every one is
    fully opaque. What it prevents is the case that has not happened
    yet: JPEG cannot hold alpha, and a bare .convert("RGB") on a genuine
    cut-out discards the channel and leaves whatever was underneath,
    which is usually solid black. A pack cover is exactly the kind of
    image people export with a transparent background.

    White, where a MODEL preview is flattened onto the WebUI's `#eee`
    (rendering/encode.py's PREVIEW_BACKGROUND). The two are different
    because the images are: a rendered mesh is a silhouette cropped to
    its own alpha and has to sit on what the page puts behind it, while
    a cover is a photograph that fills its frame, whose alpha - when it
    has one at all - is a cut-out somebody made on white.

    The mechanics moved to rendering/encode.py when the model previews
    needed the same operation; the choice of colour stayed here, because
    it is a fact about covers.
    """
    return encode.flattened(image, background=(255, 255, 255))


def _jpeg_bytes(image: Image.Image) -> bytes:
    return encode.jpeg_bytes(image)


@dataclass
class CoverBackfillResult:
    processed: int = 0
    rendered: int = 0
    skipped_by_reason: dict[str, int] = field(default_factory=dict)
    # Covers (or cover videos) the server could not open, each logged
    # with its reason (architecture.md, "Library permissions"). Also
    # counted in the skips above, as "unreadable".
    access: access_problems.Tally = field(default_factory=access_problems.Tally)

    @property
    def skipped_count(self) -> int:
        return sum(self.skipped_by_reason.values())

    def describe_skips(self) -> str:
        labels = {reason.value: reason.label for reason in SkipReason}
        ordered = sorted(self.skipped_by_reason.items(), key=lambda kv: (-kv[1], kv[0]))
        return ", ".join(f"{count} {labels.get(value, value)}" for value, count in ordered)


class CoverProgress(Protocol):
    """Same shape as execution.thumbnailing.ThumbnailProgress, so the
    WebUI's job panel adapter is the existing one rather than a new
    one. A "unit" here is one pack."""

    def scan_started(self) -> None: ...
    def scan_finished(self, total_units: int) -> None: ...
    def unit_started(self, index: int, total: int, name: str) -> None: ...
    def unit_finished(
        self, index: int, total: int, name: str, elapsed_seconds: float, rendered: bool, skipped_as: str
    ) -> None: ...


def _ensure_poster(
    pack_dir: Path, video_relative_path: str, poster_relative_path: str, *, again: bool = False
) -> bool | Image.Image:
    """Make sure a video cover's poster frame exists on disk. Returns whether
    there is one afterwards - or the frame itself, when it was rendered and
    could not be written: a share mounted read-only, or one that refuses. The
    cover still gets its thumbnail, made from the frame in memory, and the
    file on disk is written by a later render once the library takes it.

    Written here rather than at detection time because this is already
    the one place that turns a cover row into bytes, so a poster deleted
    by hand - or an `_img_` folder swept away - heals on the next render
    instead of leaving a row pointing at nothing. Detection stays a
    reader, which is what lets reconcile call it over a whole library
    without writing into every pack it looks at.

    Never raises, the same rule as its caller: a video that will not
    decode is a fact about the file, and a pack with no cover is an
    ordinary state the WebUI already draws.

    An `_img_` folder that is a link, or a poster path that resolves out of
    the pack, gets no poster: writing through the staging-then-rename below is
    safe against a linked FILE, which the rename replaces, but not against a
    linked folder, and the exists() check would read a linked poster wherever
    it points. Intake removes every link an archive carries in, so this is for
    a pack that reconcile adopted or someone arranged by hand.

    `again` draws it even when one is there, replacing it: a video chosen
    by hand, or changed under its name (draw_video_cover).
    """
    poster = pack_dir / poster_relative_path
    try:
        if (pack_dir / IMG_FOLDER_NAME).is_symlink():
            raise RuntimeError(f"{pack_dir / IMG_FOLDER_NAME} is a symbolic link")
        ensure_within(poster, pack_dir, action="write a poster to", root_label="the pack folder")
    except (RuntimeError, OSError) as exc:
        logger.warning("no poster written for %s: %s", video_relative_path, exc)
        return False
    if poster.exists() and not again:
        return True
    try:
        image = render_poster(pack_dir / video_relative_path)
    except (PosterUnavailable, OSError) as exc:
        logger.warning("no poster rendered from %s: %s", video_relative_path, exc)
        return False
    try:
        library_permissions.make_dirs(poster.parent)
        # Through a temporary name in the same directory, then renamed:
        # a half-written JPEG that a later pass would find and trust is
        # the one failure mode an interrupted render can leave behind.
        staging = poster.with_name(poster.name + ".partial")
        image.save(staging, format="JPEG", quality=90)
        library_permissions.apply(staging)
        staging.replace(poster)
    except OSError as exc:
        logger.warning(
            "could not write poster %s: %s", poster_relative_path, access_problems.describe(poster.parent, exc)
        )
        return image
    return True


def _render_cover_row(pack_dir: Path, row: Any) -> CoverRender | None:
    """A cover row's thumbnail, or None for a video cover with no poster
    to be had. The poster written beside the video when the library takes
    it, and made in memory when it does not (_ensure_poster)."""
    if row["video_path"]:
        poster = _ensure_poster(pack_dir, row["video_path"], row["relative_path"])
        if poster is False:
            return None
        if poster is not True:
            return CoverRender(image=_cover_bytes(poster))
    return render_cover_thumbnail(pack_dir / row["relative_path"])


def render_and_record(conn: sqlite3.Connection, pack_id: int, pack_dir: Path) -> bool:
    """Render this pack's detected cover and store it. Returns whether
    an image was produced.

    Never raises: a cover that will not decode is a fact about the file,
    and must not turn a successfully-extracted unit into a failed one.
    The reason is logged with its path, the same rule the backfill
    below follows.
    """
    row = library_db.get_pack_cover(conn, pack_id)
    if row is None:
        return False
    render = _render_cover_row(pack_dir, row)
    if render is None:
        return False
    if render.image is None:
        logger.warning("no cover rendered for %s: %s", row["relative_path"], render.describe())
        return False
    library_db.record_pack_cover_thumbnail(conn, pack_id, render.image)
    return True


@background_priority()
def generate_missing_pack_covers(
    config: Config,
    on_progress: CoverProgress | None = None,
    *,
    cancel: threading.Event | None = None,
    folder_id: int | None = None,
    way: Way = ALONE,
) -> CoverBackfillResult:
    """Renders every detected-but-unrendered cover in the whole library -
    or in the one library `folder_id` names, for that library's import.

    Detection is reconcile's job, rendering is this one's - the same
    split as `models` rows and their thumbnails, and for the same
    reason: reconcile walks the tree and must not also decode a few
    thousand JPEGs while holding the library's attention.

    Single-threaded on purpose, unlike the model backfill. That one spends
    ~37 s per model in a mesh renderer and needed processes; this one
    decodes an image whose median size in the real library is 89 kB.
    Interrupt/resume works the same way regardless: every render commits
    on its own, so a re-run picks up exactly what is still missing - which
    is also the whole of what `cancel` needs.

    `way`: a look's, which holds the library for one cover at a time
    (execution/giving_way.py), and asks for each again once something else
    has had it since the list was made.
    """
    conn = library_db.connect(config.database_path)
    result = CoverBackfillResult()
    try:
        library_db.initialize_schema(conn)
        listed = way.mark()
        pending = library_db.list_pack_covers_missing_thumbnail(conn, folder_id)

        if on_progress is not None:
            on_progress.scan_started()
        total = len(pending)
        if on_progress is not None:
            on_progress.scan_finished(total)

        for index, row in enumerate(pending):
            # At the TOP here, unlike the thumbnail backfill's
            # (cancellation.py explains the two shapes): a cover is one
            # image decode, measured at ~12 ms against the real library,
            # so there is no finished work to protect by checking at the
            # bottom and "do not start another one" is the clearer read.
            if is_cancelled(cancel):
                logger.info(
                    "cover backfill stopped on request after %d of %d pack(s)", result.processed, total
                )
                break
            name = row["display_name"]
            if on_progress is not None:
                on_progress.unit_started(index, total, name)
            start = time.monotonic()
            with way.turn() as mine:
                if not mine:
                    break
                if way.changed_since(listed):
                    again = library_db.list_pack_covers_missing_thumbnail(conn, folder_id, pack_id=row["pack_id"])
                    if not again:
                        # Drawn, changed or gone meanwhile: nothing is owed.
                        if on_progress is not None:
                            on_progress.unit_finished(index, total, name, time.monotonic() - start, False, "")
                        continue
                    row = again[0]
                pack_dir = Path(row["stl_out_path"])
                # A video cover's image does not exist until something makes
                # it. The accept path calls this through render_and_record;
                # the backfill did not, so a video cover DETECTED BY
                # RECONCILE could never be rendered - it failed forever on
                # the poster it was waiting for (found, repairing three
                # packs whose covers reconcile had just re-detected). Every
                # other caller of a cover row goes through one of these two,
                # which is why this is the whole gap.
                render = _render_cover_row(pack_dir, row)
                if render is not None and render.image is not None:
                    library_db.record_pack_cover_thumbnail(conn, row["pack_id"], render.image)
            if render is None:
                _report_unopenable(pack_dir / row["video_path"], result.access)
                result.processed += 1
                reason = SkipReason.UNREADABLE.value
                result.skipped_by_reason[reason] = result.skipped_by_reason.get(reason, 0) + 1
                if on_progress is not None:
                    on_progress.unit_finished(
                        index, total, name, time.monotonic() - start, False,
                        "no poster could be made from the video",
                    )
                continue
            result.processed += 1
            if render.image is not None:
                result.rendered += 1
                skipped_as = ""
            else:
                reason = render.reason.value if render.reason else SkipReason.RENDER_ERROR.value
                result.skipped_by_reason[reason] = result.skipped_by_reason.get(reason, 0) + 1
                skipped_as = render.describe()
                refused = (
                    _report_unopenable(pack_dir / row["relative_path"], result.access)
                    if render.reason is SkipReason.UNREADABLE
                    else None
                )
                if refused is not None:
                    skipped_as = f"{SkipReason.UNREADABLE.label}: {refused}"
                else:
                    # Logged with the path, not silently swallowed: this
                    # runs in the parent process, so unlike the model
                    # renderers a log call here is actually seen.
                    logger.warning("no cover rendered for %s: %s", row["relative_path"], skipped_as)
            if on_progress is not None:
                on_progress.unit_finished(
                    index, total, name, time.monotonic() - start, render.image is not None, skipped_as
                )
    finally:
        conn.close()
    result.access.log_summary("the cover backfill")
    return result


def _report_unopenable(path: Path, tally: access_problems.Tally) -> str | None:
    """If the server cannot open `path`, log why - once, through the
    access logger - and return the reason; None if it opens."""
    exc = access_problems.open_error(path)
    return None if exc is None else tally.add(path, exc, doing="read")


def shared_cover_sha1s(
    conn: sqlite3.Connection, candidates: Iterable[tuple[int, CoverCandidate | None]]
) -> frozenset[str]:
    """The image bytes more than one pack picked, and which therefore
    belong to none of them - the vendor-logo rule, decided over a whole
    set of candidates, (pack_id, candidate), before any of them is
    written.

    Measured on one library: 46 of 246 packs contain the same
    byte-identical `logo.jpeg`, so the only-image rule would have made one
    company's logo the cover of 46 unrelated packs. Across the whole of a
    large library it is 491 covers.

    **Over the finished set, never incrementally.** An "is this image
    already some other pack's cover?" check while detecting keeps
    whichever pack happened to be walked first and drops the other 45,
    which makes the answer depend on directory order. This is the same
    whatever order they arrived in: if the bytes are shared, none of them
    is a cover.

    **A pack kept in two libraries is one pack**
    (library_db.shared_among_packs): two packs holding the same models -
    paths and sizes - share a picture because they are the same pack, not
    because a vendor put its logo in both.

    Written as "everything except the exemptions" rather than as a list
    of the rules it covers, so a rule added later is swept by default
    instead of silently escaping a list nobody remembered to extend.
    """
    return library_db.shared_among_packs(
        conn,
        (
            (pack_id, candidate.sha1)
            for pack_id, candidate in candidates
            if candidate is not None and candidate.source not in SWEEP_EXEMPT_SOURCES
        ),
    )


def is_shared_cover(candidate: CoverCandidate | None, shared_sha1s: frozenset[str]) -> bool:
    """Whether the vendor-logo rule rejects this candidate.

    A function rather than a comparison at the call site because it has
    TWO halves and the second is easy to leave out: the sha1 must be
    shared AND the source must not be exempt. Dropping the exemption
    check silently deletes the `named` covers of every pack that happens
    to share bytes with two others - which is the real
    `… Supported files.jpg` / `… Unsupported files.jpg` case, and is what
    tests/unit/test_covers.py caught the first time this was written
    inline.
    """
    return (
        candidate is not None
        and candidate.source not in SWEEP_EXEMPT_SOURCES
        and candidate.sha1 in shared_sha1s
    )


def record_cover(conn: sqlite3.Connection, pack_id: int, candidate: CoverCandidate | None) -> str | None:
    """Writes one pack's cover row from an already-chosen candidate, or
    clears it when there is none. Returns the source that was written, or
    None when nothing changed and when nothing was found.

    Split out of detect_cover so a caller that has decided a candidate
    should NOT be recorded - execution/reconcile.py, holding the whole
    set and therefore able to apply the vendor-logo rule before writing
    rather than by deleting afterwards - can pass None and get the same
    clearing behaviour, instead of writing a row and taking it out again.

    A pack that HAD a cover and no longer has one loses the row - an
    image deleted from the pack root is drift like any other, and
    reconcile's whole job is to notice drift. An 'admin' cover is the
    exception and is left alone entirely: library_db.set_pack_cover
    refuses to overwrite one, and this refuses to delete one.
    """
    if candidate is None:
        existing = library_db.get_pack_cover(conn, pack_id)
        if existing is not None and existing["source"] != COVER_SOURCE_ADMIN:
            library_db.clear_pack_cover(conn, pack_id)
        return None
    if library_db.set_pack_cover(
        conn,
        pack_id,
        candidate.relative_path,
        candidate.source,
        candidate.sha1,
        video_path=candidate.video_path,
    ):
        return candidate.source
    return None


def would_change(conn: sqlite3.Connection, pack_id: int, candidate: CoverCandidate | None) -> bool:
    """Whether record_cover would write or clear the pack's cover."""
    existing = library_db.get_pack_cover(conn, pack_id)
    if existing is None or existing["source"] == COVER_SOURCE_ADMIN:
        return existing is None and candidate is not None
    return candidate is None or (
        existing["relative_path"], existing["source"], existing["source_sha1"], existing["video_path"]
    ) != (candidate.relative_path, candidate.source, candidate.sha1, candidate.video_path)


def detect_cover(
    conn: sqlite3.Connection,
    pack_id: int,
    pack_dir: Path,
    pack_name: str,
    manifest_entries: Sequence[tuple[str, int]],
    marketing_db: MarketingStringDB,
) -> str | None:
    """Find and record ONE pack's cover, for a caller that has only that
    pack in hand - the runner's accept path and the WebUI's clear-cover
    action. Both follow it with the deleting sweep, because a single pack
    cannot see whether its bytes are shared.

    A caller holding the whole library uses find_cover, shared_cover_sha1s
    and record_cover instead, which reaches the same end state without
    writing rows it is about to remove.

    **A pick other packs hold is not taken**: the sweep finds a logo only
    while two packs have it for a cover, and after a reading of the
    library none has, so the one pack picked for alone got the logo back.
    Its fallback is taken instead, and when other packs have the pick for
    a cover, theirs go, as the sweep would take them (shared_elsewhere).
    """
    candidate = find_cover(
        pack_dir,
        pack_name,
        manifest_entries,
        marketing_db,
        # The archive's own pictures count as pictures, and the Settings
        # page says whether a video beats them. This caller has the
        # connection, so it asks rather than making find_cover reach for
        # one.
        original_images=library_db.pack_original_images(conn, pack_id),
        prefer_video=settings.saved_or_default(conn, settings.PREFER_VIDEO_COVER),
    )
    as_cover, in_them = shared_elsewhere(conn, pack_id, candidate, pack_dir)
    if as_cover or in_them:
        library_db.drop_automatic_covers(
            conn, [row["pack_id"] for row in as_cover], candidate.sha1, SWEEP_EXEMPT_SOURCES
        )
        candidate = candidate.fallback
    return record_cover(conn, pack_id, candidate)


def shared_elsewhere(
    conn: sqlite3.Connection, pack_id: int, candidate: CoverCandidate | None, pack_dir: Path
) -> tuple[list[sqlite3.Row], list[sqlite3.Row]]:
    """The vendor-logo rule for one pack picked for without its library:
    the packs whose automatic cover its pick is too, and those that hold
    the same picture, each as `pack_id` and `display_name`. The second is
    asked only of a pick that is not the pack's cover already. A reading
    of the library took a logo from every pack that had it, so no pack has
    it for a cover, and one pack picked for alone was given it back.

    A pack holding the same models does not count, as in
    library_db.shared_among_packs: it is this pack kept in another
    library, and its picture is no vendor's.

    The picture is looked up by its bytes. A run files its pack before the
    content index has read it, so a file the index does not have yet is
    hashed from `pack_dir`; one that cannot be read counts as held by no
    other pack."""
    if candidate is None or candidate.source in SWEEP_EXEMPT_SOURCES:
        return [], []

    def apart(others: list[sqlite3.Row]) -> list[sqlite3.Row]:
        digests = library_db.model_list_digests(conn, [pack_id, *(row["pack_id"] for row in others)])
        mine = digests.get(pack_id, pack_id)
        return [row for row in others if digests.get(row["pack_id"], row["pack_id"]) != mine]

    as_cover = apart(library_db.automatic_covers_of_others(conn, candidate.sha1, pack_id, SWEEP_EXEMPT_SOURCES))
    now = library_db.get_pack_cover(conn, pack_id)
    if as_cover or (now is not None and now["source_sha1"] == candidate.sha1):
        return as_cover, []
    relative_path = candidate.video_path or candidate.relative_path
    content = library_db.file_content(conn, pack_id, relative_path)
    if content is None:
        try:
            content = _content_of(pack_dir / relative_path)
        except OSError:
            return [], []
    return [], apart(library_db.other_packs_with_content(conn, pack_id, *content))


def _content_of(path: Path) -> tuple[bytes, int]:
    """A file's SHA-256 and size, as the content index records them."""
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as fh:
        while chunk := fh.read(1 << 20):
            digest.update(chunk)
            size += len(chunk)
    return digest.digest(), size
