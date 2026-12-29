"""Whether a model file is corrupted (architecture.md, "Corrupted files").

A model's file can be damaged on the disk without anybody knowing: STLs were found
scrambled for the last 13-74% of their bytes. A file is one of four kinds, or
sound:

- **Holds no model** (`no_model`): its bytes are something else, and no
  kind of file this tool knows - a picture under a model's name is the
  extensions check's, which renames it.
- **Empty** (`empty`): it holds no triangles, and nothing in it says it
  was meant to.
- **Cut short** (`cut_short`): it stops before its end - fewer records
  than its header counts, a header that never got its count, text that
  stops inside a facet or a line, a tail of zero bytes where the rest of
  a download never arrived, a zip with no end.
- **Damaged** (`damaged`): part of it is scrambled - a coordinate no
  model has, or a block of bytes that are not text in a text STL.

**A sound file is never to be marked, and a bad one may slip**: a user may delete
a multipart model whole when one part is marked, so a mark on a sound part costs
the set.

A `.blend` is judged by its blocks, not its meshes (judge_blend): no Blender file
is called empty for holding no triangles, and one stops early, or is scrambled,
where its run of blocks does.

A PURE JUDGEMENT of bytes, the same whoever asks: the thumbnail worker
judges what it read to draw (stl_thumbnail, obj_thumbnail,
threemf_thumbnail), and reads again only for a file that is already
strange - one its reader failed on, or longer than its records. Nothing
here writes anything, and nothing here raises for a file it cannot read:
that file is not judged (None), never judged sound.

Never marked, whatever its reader made of it: blocks of non-finite triangles with
nothing else wrong; a text STL whose every facet is whole and that ends without
`endsolid`; stray text between facets or after the end; a binary STL ending on a
whole record whose header counts up to COUNT_SLACK more triangles than it holds,
none scrambled; a model drawn big, far-out triangles small next to where they lie
(DRAWN_BIG_EDGE_SHARE); a reader's failure for a reason named nowhere here (a
format version, a bug of ours, a file over the render limit); and the formats this
does not judge, whose readers' failures are no evidence of damage.
"""

from __future__ import annotations

import gzip
import os
import struct
import zlib
from compression import zstd
from typing import BinaryIO, NamedTuple

import numpy as np

from omnichest3d import content_kinds

DAMAGED = "damaged"
CUT_SHORT = "cut_short"
EMPTY = "empty"
NO_MODEL = "no_model"
#: Every kind, in the order a file is tested for them: the first that
#: holds is the file's.
KINDS = (NO_MODEL, EMPTY, CUT_SHORT, DAMAGED)
#: Each kind in words, as the log and the pages name it.
LABELS = {NO_MODEL: "holds no model", EMPTY: "empty", CUT_SHORT: "cut short", DAMAGED: "damaged"}

#: A coordinate no model has - a kilometre, in the millimetres models are
#: drawn in: a file holding one finite is damaged, unless it is a model
#: drawn big (DRAWN_BIG_EDGE_SHARE).
WILD_COORDINATE = 1e6
#: A far-out triangle - one holding a coordinate of WILD_COORDINATE or
#: more - is small next to where it lies when its longest edge is under
#: this share of its farthest corner's distance from the origin; a file
#: most of whose far-out triangles are (more than half) is a model drawn
#: big, and none of them is damage. A real triangle far out is small
#: next to its distance; a scrambled record flings a corner, or all
#: three, as far as its numbers go. Measured on the 1,821,376 far-out
#: triangles of real damaged files: no file had more than 1.5% under a
#: quarter, most none; a sound model scaled by 100,000, 99.99%.
DRAWN_BIG_EDGE_SHARE = 0.25
#: How many more triangles than a binary STL holds its header may count
#: and the file still be whole, when it ends on a whole record and none
#: of its records is scrambled: an exporter's miscount, not a download
#: cut short, which stops partway through a record 49 times in 50 and is
#: short by far more. `bumblebee.stl` (Transformers) holds 1,274,902 of
#: the 1,274,903 its header counts and `CTRifle1.stl` (Dark Fire
#: Designs, *Save by Asura3D*) 221,436 of 221,437, every triangle sound,
#: and both open in every slicer; the live files cut short were short by
#: 21% or more, or stopped partway through a record.
COUNT_SLACK = 10
#: How far a stated normal's length may be from 1 and still be one a
#: slicer wrote.
UNIT_TOLERANCE = 1e-3
#: A binary STL holds no model when fewer than half its records have
#: coordinates a model can have (NEAR_SHARE) and fewer than one in twenty
#: of them states a normal a writer writes (BELIEVABLE_SHARE). Measured:
#: the files holding something else - ZBrush documents, an NTFS directory
#: record, an S3 error page - had at most 17.5% and 2.3%; every sound
#: file of 3,783 sampled 100% and at least 10.5%, and the most damaged
#: file 25.7% and 25.3%. Either alone fails a sound file: some writers
#: state normals along no face, and a damaged file's scrambled part has
#: no coordinate a model has.
NEAR_SHARE = 0.5
BELIEVABLE_SHARE = 0.05
# The outermost points on each side the outline of a damaged file's sound
# part does not count, and the margin around it, as a share of its
# diagonal.
_OUTLINE_STRAYS = 32
_OUTLINE_MARGIN = 0.05

# Binary STL: 80 free-form header bytes, a 4-byte triangle count, then
# 50-byte records - numpy-stl's Mesh.dtype, written out so that judging a
# file needs no reader.
HEADER_BYTES = 80
COUNT_BYTES = 4
RECORD = np.dtype([("normals", "<f4", (3,)), ("vectors", "<f4", (3, 3)), ("attr", "<u2", (1,))])
#: How many records the reading judge holds at a time.
_CHUNK_RECORDS = (1 << 24) // RECORD.itemsize
#: More triangles than any STL holds - a 5 GB file, where the library's
#: largest is 1 GB: a header counting more is not counting, its start
#: overwritten (the Nature Tiles files open with a Windows manifest).
CREDIBLE_COUNT = 10**8
#: The share of the records after a binary header's count that must be
#: believable for them to be drawn: of 70 files sampled with records
#: past their count, 68 held 98.6-100% and two about 1% - a ZBrush
#: document, and a text STL after a binary one.
PAST_COUNT_SHARE = 0.5
#: The zero bytes a file must end in to have stopped early: a disk block,
#: which a download that never finished leaves unwritten at the least.
#: Fewer are a writer's padding - a sound record often ends in a few.
ZERO_TAIL_BYTES = 4096
#: Where a zip's end record must start, at the furthest: 22 bytes of it
#: and a comment of up to 65,535 after.
_ZIP_END_REACH = 22 + 0xFFFF


class Verdict(NamedTuple):
    """A file's kind - one of KINDS, or None for sound - and the clause
    that says how, as `detail`: *728,748 of its 838,940 triangles are
    sound*. A tuple, so that library_db stores it without knowing it."""

    kind: str | None = None
    detail: str = ""

    @property
    def corrupted(self) -> bool:
        return self.kind is not None

    def describe(self) -> str:
        return f"{LABELS[self.kind]}: {self.detail}" if self.kind else "sound"


SOUND = Verdict()


# --- damage, whatever the format -------------------------------------


def sound_mask(vectors: np.ndarray, stated_normals: np.ndarray | None = None) -> np.ndarray | None:
    """Which of a damaged file's triangles are sound, as a mask - or None
    for a file that is not damaged. The renderer draws exactly this part
    (mesh_render._sound_part), and a damaged verdict counts exactly it, so
    the two never disagree.

    Some STLs took minutes where others their size took two seconds -
    10:58 for a 48.71 MB one. They were damaged: a sound model for most of
    the file, then records still 50 bytes apart but holding scrambled
    numbers, with coordinates up to 3.4e38. Two things followed from those
    bounds. vtkCleanPolyData's point locator divides them into buckets, so
    the whole model fell into one and each of 700,000 points was compared
    with the others - 312 of one file's 326 s. And the camera framed them,
    so the model was a speck and the picture was a few shards.

    DAMAGED means a finite coordinate no model has (WILD_COORDINATE).
    Scrambled numbers are mostly of that size, so every damaged file has
    them, and a sound one does not - but for a model drawn big, whose
    far-out triangles are small next to where they lie (_drawn_big): it is
    not damaged, and is drawn whole, as any model is. Non-finite triangles
    alone are NOT damage: hundreds of real files hold blocks of NaN
    triangles, mostly in multiples of 16, the rest of the file sound, and
    the renderer goes on drawing them exactly as before.

    In a damaged file this keeps:

    * what has finite, believable coordinates and some area;
    * of that, only what states a unit-length normal, as slicers write
      them - where at least half of it does. Scrambled records with
      believable coordinates are common (59,699 in one file) and almost
      never state one (0 or 1 a file), while every sound record but one
      does. Below half, the file's writer does not state unit normals
      (numpy-stl's own saves do not normalise), and nothing is dropped
      for it;
    * of that, what lies inside the outline of it, plus a margin, the
      outermost few points on each side not counted - so that the stray
      scrambled record that does state a unit normal cannot stretch the
      frame again. Where unit normals are not stated, the outline is of
      everything believable, and the scrambled records inside it are
      still drawn: such a file may still show shards.

    A record whose normal is near zero but not zero is a sliver with no
    area to see, so leaving those out of a damaged file changes nothing
    drawn. Measured on four damaged files: each drawn as exactly its
    sound part, in 1-3 s.
    """
    if vectors.size == 0:
        return None
    with np.errstate(invalid="ignore"):
        finite = np.isfinite(vectors)
        wild = (finite & (np.abs(vectors) >= WILD_COORDINATE)).any(axis=(1, 2))
        if not wild.any() or _drawn_big(int(wild.sum()), int(_small_where_they_lie(vectors[wild]).sum())):
            return None
        keep = finite.all(axis=(1, 2)) & ~wild
        held = np.where(keep[:, None, None], vectors, 0).astype(np.float64)
        keep &= np.linalg.norm(np.cross(held[:, 1] - held[:, 0], held[:, 2] - held[:, 0]), axis=1) > 0
        del held
        if stated_normals is not None and len(stated_normals) == len(vectors):
            length = np.linalg.norm(np.asarray(stated_normals, dtype=np.float64), axis=1)
            unit = np.abs(length - 1) < UNIT_TOLERANCE
            if (keep & unit).sum() * 2 >= keep.sum():
                keep &= unit
        if not keep.any():
            return keep
        points = vectors[keep].reshape(-1, 3).astype(np.float64)
        strays = min(_OUTLINE_STRAYS, (len(points) - 1) // 2)
        low = np.partition(points, strays, axis=0)[strays]
        high = np.partition(points, len(points) - 1 - strays, axis=0)[len(points) - 1 - strays]
        margin = _OUTLINE_MARGIN * float(np.linalg.norm(high - low))
        keep &= ((vectors >= low - margin) & (vectors <= high + margin)).all(axis=(1, 2))
    return keep


def damage(vectors: np.ndarray, stated_normals: np.ndarray | None = None) -> Verdict | None:
    """DAMAGED, counting the sound part the renderer draws, or None."""
    mask = sound_mask(vectors, stated_normals)
    if mask is None:
        return None
    return Verdict(DAMAGED, f"{int(mask.sum()):,} of its {len(vectors):,} {_triangles(len(vectors))} are sound")


def _small_where_they_lie(vectors: np.ndarray) -> np.ndarray:
    """Which of these far-out triangles are small next to where they lie:
    the longest edge under DRAWN_BIG_EDGE_SHARE of the farthest corner's
    distance from the origin. A triangle with no area - its corners at
    one point, as zeroed or repeated numbers leave them - is no
    triangle a model has, and a corner that is not finite makes neither
    small."""
    with np.errstate(invalid="ignore", over="ignore"):
        held = np.asarray(vectors, dtype=np.float64).reshape(-1, 3, 3)
        edge = np.linalg.norm(held - np.roll(held, 1, axis=1), axis=2).max(axis=1)
        distance = np.linalg.norm(held, axis=2).max(axis=1)
        area = np.linalg.norm(np.cross(held[:, 1] - held[:, 0], held[:, 2] - held[:, 0]), axis=1)
        return np.isfinite(distance) & (area > 0) & (edge < DRAWN_BIG_EDGE_SHARE * distance)


def _drawn_big(far: int, small: int) -> bool:
    """Whether a file whose `far` far-out triangles hold `small` small next
    to where they lie is a model drawn big: more than half of them."""
    return small * 2 > far


# --- STL ---------------------------------------------------------------


class TextStl(NamedTuple):
    """What reading a text STL found, beyond its whole facets
    (stl_thumbnail._read_text): how many facets began, how many bytes are
    not text and are not the file's trailing zeros, how many trailing
    zero bytes there are, whether it ends inside a facet, whether an
    `endsolid` follows its last facet, and how many bytes are not whole
    facets (LoadedStl.skipped)."""

    whole: int
    begun: int
    not_text: int
    zero_tail: int
    ends_inside: bool
    closed: bool
    skipped: int


def judge_text_stl(text: TextStl, vectors: np.ndarray, normals: np.ndarray) -> Verdict:
    """A text STL, from what reading it found.

    Stray text is not damage: a line of four letters between two whole
    facets (`Abuma_faixa.stl`), or a seller's e-mail address after
    `endsolid` (`sla_hand right.stl`) - `skipped` counts both, so it is
    not the test. Bytes that are not text and broke a facet are:
    `Taurus.stl` holds 65,536 bytes of something else, on a 4 KB
    boundary, a block of the file overwritten. Zeros after `endsolid`
    are a writer's padding, and nothing."""
    if text.zero_tail >= ZERO_TAIL_BYTES and not text.closed:
        after = f"after {text.whole:,} whole {_facets(text.whole)}" if text.whole else "before any facet"
        return Verdict(CUT_SHORT, f"ends in {text.zero_tail:,} zero bytes, {after}")
    if text.ends_inside:
        return Verdict(CUT_SHORT, f"ends inside a facet, after {text.whole:,} whole {_facets(text.whole)}")
    if not text.whole:
        return Verdict(EMPTY, "holds no facets" if not text.begun else "holds no whole facet")
    if text.not_text and text.begun > text.whole:
        return Verdict(
            DAMAGED, f"{text.skipped:,} bytes among its {text.whole:,} whole {_facets(text.whole)} are something else"
        )
    return damage(vectors, normals) or SOUND


def judge_binary_stl(head: bytes, size: int, normals: np.ndarray, vectors: np.ndarray) -> Verdict | None:
    """A binary STL, from the records its reader loaded - or None when
    they are not every record the file holds (one longer than the
    records its header counts, or one counting 0 that was read as none):
    then judge_stl_file reads it."""
    if size < HEADER_BYTES + COUNT_BYTES or len(vectors) != _records_in(size):
        return None
    if _known_otherwise(head, size, "stl"):
        return SOUND
    tally = _Tally()
    for start in range(0, len(vectors), _CHUNK_RECORDS):
        tally.add(normals[start : start + _CHUNK_RECORDS], vectors[start : start + _CHUNK_RECORDS])
    mask = sound_mask(vectors, normals) if tally.wild else None
    sound = None if mask is None else int(mask.sum())
    verdict = _binary_verdict(head, size, _count(head), tally, sound)
    if verdict is not None:
        return verdict
    if sound is not None:
        return Verdict(DAMAGED, f"{sound:,} of its {len(vectors):,} {_triangles(len(vectors))} are sound")
    return SOUND


def judge_stl_file(handle: BinaryIO, size: int, head: bytes) -> Verdict:
    """A binary STL read for this alone, a chunk of records at a time, so
    a file of any size is judged in bounded memory: for the file its
    reader failed on, and the file longer than its records. Every record
    its size holds is read, whatever the header counts - a file holding
    something else counts whatever its first bytes say."""
    return read_stl_file(handle, size, head).verdict


class StlRecords(NamedTuple):
    """What reading a binary STL's records found: its verdict, and
    whether it holds believable records past the ones its header counts,
    which its reader draws too."""

    verdict: Verdict
    past_count: bool = False


def read_stl_file(handle: BinaryIO, size: int, head: bytes) -> StlRecords:
    """judge_stl_file's reading, with what the check job asks of it too."""
    if size < HEADER_BYTES + COUNT_BYTES:
        return StlRecords(_too_short(head, size))
    if _known_otherwise(head, size, "stl"):
        return StlRecords(SOUND)
    count = _count(head)
    whole = _read_tally(handle)
    if count and count < whole.held:
        counted = _read_tally(handle, count)
        past = whole.held - counted.held
        if whole.believable - counted.believable >= PAST_COUNT_SHARE * past:
            # Sound triangles a header counted short: its reader reads
            # them all, so all of them are what is judged.
            sound = _sound_count(handle) if whole.wild else None
            verdict = _binary_verdict(head, size, count, whole, sound) or _damaged(whole, sound) or SOUND
            return StlRecords(verdict, past_count=True)
        # Its reader reads the records the header counts: those are what
        # is judged, and the rest only for holding something else.
        sound = _sound_count(handle, count) if counted.wild else None
        verdict = _foreign(head, size, whole) or _foreign(head, size, counted) or _damaged(counted, sound) or SOUND
        return StlRecords(verdict)
    sound = _sound_count(handle) if whole.wild else None
    return StlRecords(_binary_verdict(head, size, count, whole, sound) or _damaged(whole, sound) or SOUND)


def judge_unread_stl(path: os.PathLike[str] | str) -> Verdict | None:
    """judge_stl_file, opening the file: for the binary STL whose reader
    raised. None when it cannot be read either - an unreadable file is
    not judged."""
    try:
        with open(path, "rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            head = handle.read(content_kinds.HEAD_BYTES)
            return judge_stl_file(handle, size, head)
    except (OSError, ValueError, MemoryError):
        return None


class _Tally:
    """Counts over a binary STL's records, a chunk at a time: how many
    there are, how many have coordinates a model can have (`near`), how
    many of those state a normal a writer writes (`believable`), how many
    hold a coordinate no model has (`wild`), whether any byte of them is
    not zero, and how many all-zero records it ends in.

    A model drawn big is told only once every chunk is in: its far-out
    records are counted apart (`far`, and of them `far_small`, small next
    to where they lie, and `far_believable`) and are coordinates a model
    can have, none of them wild, when more than half are small."""

    def __init__(self) -> None:
        self.held = 0
        self._near = 0
        self._believable = 0
        self.far = 0
        self.far_small = 0
        self.far_believable = 0
        self.nonzero = False
        self.zero_tail = 0

    @property
    def drawn_big(self) -> bool:
        return _drawn_big(self.far, self.far_small)

    @property
    def near(self) -> int:
        return self._near + (self.far if self.drawn_big else 0)

    @property
    def believable(self) -> int:
        return self._believable + (self.far_believable if self.drawn_big else 0)

    @property
    def wild(self) -> int:
        return 0 if self.drawn_big else self.far

    def add(self, normals: np.ndarray, vectors: np.ndarray, raw: np.ndarray | None = None) -> None:
        """One chunk. A sound file's records cost a few passes of plain
        comparisons: the face normals that judge a stated normal are
        worked out only for records whose normal is not of unit length,
        and the zero records are looked for only when the chunk ends in
        one."""
        normals = np.asarray(normals, dtype=np.float32).reshape(-1, 3)
        vectors = np.asarray(vectors, dtype=np.float32).reshape(-1, 3, 3)
        flat = vectors.reshape(len(vectors), 9)
        with np.errstate(invalid="ignore", over="ignore"):
            magnitude = np.abs(flat)
            near = (magnitude < WILD_COORDINATE).all(axis=1)
            far = ((magnitude >= WILD_COORDINATE) & (magnitude != np.inf)).any(axis=1)
            believable = near & _stated_normal(normals, vectors, near)
        self.held += len(vectors)
        self._near += int(near.sum())
        self._believable += int(believable.sum())
        if far.any():
            at = np.flatnonzero(far)
            out = vectors[at]
            self.far += len(at)
            self.far_small += int(_small_where_they_lie(out).sum())
            # Scrambled bytes hold signalling NaNs, and widening one to
            # float64 raises numpy's "invalid value"; the near records
            # are judged under the same errstate above.
            with np.errstate(invalid="ignore", over="ignore"):
                stated = _stated_normal(normals[at], out, np.ones(len(at), dtype=bool))
            self.far_believable += int(stated.sum())
        self._zeros(normals, flat, raw)

    def _zeros(self, normals: np.ndarray, flat: np.ndarray, raw: np.ndarray | None) -> None:
        if not len(flat):
            return
        if raw is not None:
            last = bool(raw[-1:].view(np.uint8).any())
        else:
            last = bool(flat[-1].any() or normals[-1].any())
        if last:
            self.nonzero, self.zero_tail = True, 0
            return
        if raw is not None:
            nonzero = raw.view(np.uint8).reshape(len(raw), -1).any(axis=1)
        else:
            nonzero = flat.any(axis=1) | normals.any(axis=1)
        found = np.flatnonzero(nonzero)
        if len(found):
            self.nonzero = True
            self.zero_tail = len(flat) - 1 - int(found[-1])
        else:
            self.zero_tail += len(flat)


#: How nearly a stated normal must lie along its triangle's face normal,
#: as a cosine, to be one a writer stated rather than scrambled numbers.
_ALONG = 0.99
#: How far a stated normal's squared length may be from 1: UNIT_TOLERANCE
#: on its length, to first order.
_UNIT_SQUARED = 2 * UNIT_TOLERANCE


def _stated_normal(normals: np.ndarray, vectors: np.ndarray, near: np.ndarray) -> np.ndarray:
    """Which records state a normal a writer writes: of unit length, as
    slicers write them; or, on a triangle with some area, none at all or
    one of any length along its face, as numpy-stl's own saves do.
    Scrambled numbers almost never state one of the three. The face is
    worked out only for the records whose normal is not of unit length -
    in most files, none."""
    squared = np.einsum("ij,ij->i", normals, normals)
    stated = np.abs(squared - 1) < _UNIT_SQUARED
    rest = np.flatnonzero(near & ~stated & np.isfinite(squared))
    if len(rest):
        held = vectors[rest].astype(np.float64)
        face = np.cross(held[:, 1] - held[:, 0], held[:, 2] - held[:, 0])
        area = np.linalg.norm(face, axis=1)
        normal = normals[rest].astype(np.float64)
        length = np.linalg.norm(normal, axis=1)
        along = np.abs(np.einsum("ij,ij->i", normal, face)) >= _ALONG * length * area
        stated[rest] = (area > 0) & ((length == 0) | along)
    return stated


def believable_share(records: np.ndarray) -> float:
    """The share of binary STL records (RECORD) that are believable
    triangles, as the tally judges them; 0 for none."""
    tally = _Tally()
    for start in range(0, len(records), _CHUNK_RECORDS):
        chunk = records[start : start + _CHUNK_RECORDS]
        tally.add(chunk["normals"], chunk["vectors"], chunk)
    return tally.believable / tally.held if tally.held else 0.0


def _read_tally(handle: BinaryIO, limit: int | None = None) -> _Tally:
    tally = _Tally()
    handle.seek(HEADER_BYTES + COUNT_BYTES)
    left = limit
    while left is None or left > 0:
        want = _CHUNK_RECORDS if left is None else min(left, _CHUNK_RECORDS)
        records = np.fromfile(handle, dtype=RECORD, count=want)
        if not len(records):
            break
        tally.add(records["normals"], records["vectors"], records)
        if left is not None:
            left -= len(records)
    return tally


def _binary_verdict(
    head: bytes, size: int, count: int | None, tally: _Tally, sound: int | None = None
) -> Verdict | None:
    """The kinds told by counting, in their order, or None for a file
    none of them holds: then only damage is left to ask about. `sound` is
    the sound part the renderer draws (sound_mask) where the records were
    loaded to draw; a file read for this alone counts the records with
    coordinates a model can have instead."""
    sound = tally.near if sound is None else sound
    verdict = _foreign(head, size, tally)
    if verdict is not None:
        return verdict
    if not tally.held:
        if count and count > CREDIBLE_COUNT:
            return Verdict(NO_MODEL, f"is {size:,} bytes, and what would be its header counts no triangles")
        if count:
            return Verdict(CUT_SHORT, f"holds none of the {count:,} {_triangles(count)} its header counts")
        return Verdict(EMPTY, "holds a header and no triangles")
    if count is not None and count > tally.held and not counted_a_few_over(size, count, tally.held, tally.wild):
        if count > CREDIBLE_COUNT:
            part = f"{sound:,} of its {tally.held:,} {_triangles(tally.held)} are sound"
            return Verdict(DAMAGED, f"its start is overwritten; {part}")
        scrambled = f", and {sound:,} of those are sound" if tally.wild else ""
        return Verdict(
            CUT_SHORT, f"holds {tally.held:,} of the {count:,} {_triangles(count)} its header counts{scrambled}"
        )
    held = tally.held - tally.zero_tail
    if tally.zero_tail * RECORD.itemsize >= ZERO_TAIL_BYTES:
        zeros = tally.zero_tail * RECORD.itemsize
        return Verdict(CUT_SHORT, f"ends in {zeros:,} zero bytes, after {held:,} {_triangles(held)}")
    if count == 0:
        return Verdict(CUT_SHORT, f"holds {tally.held:,} {_triangles(tally.held)}, and its header counts none")
    return None


def counted_a_few_over(size: int, count: int, held: int, wild: int = 0) -> bool:
    """Whether a binary STL whose header counts `count` triangles over the
    `held` its `size` holds is whole all the same: it ends on a whole
    record, its header counts at most COUNT_SLACK more, and none of its
    records is scrambled (`wild`). Asked by the judge and, with no records
    read, by the pre-check (stl_thumbnail.reads_whole), which reads them
    only when this holds."""
    return (
        count - held <= COUNT_SLACK and not wild and size == HEADER_BYTES + COUNT_BYTES + held * RECORD.itemsize
    )


def _foreign(head: bytes, size: int, tally: _Tally) -> Verdict | None:
    """Empty when every record is zero bytes; holding no model when most
    records have coordinates no model has and almost none is believable."""
    if tally.held and not tally.nonzero:
        if not any(head[: HEADER_BYTES + COUNT_BYTES]):
            return Verdict(EMPTY, f"all {size:,} of its bytes are zero")
        return Verdict(EMPTY, f"all {tally.held:,} of its records are zero bytes")
    if tally.held and tally.near < NEAR_SHARE * tally.held and tally.believable < BELIEVABLE_SHARE * tally.held:
        return Verdict(
            NO_MODEL, f"{_share(tally.believable, tally.held)} of its {tally.held:,} records could be triangles"
        )
    return None


def _damaged(tally: _Tally, sound: int | None) -> Verdict | None:
    """DAMAGED for records holding a coordinate no model has, counting
    `sound` of them sound."""
    if not tally.wild or sound is None:
        return None
    return Verdict(DAMAGED, f"{sound:,} of its {tally.held:,} {_triangles(tally.held)} are sound")


def _sound_count(handle: BinaryIO, limit: int | None = None) -> int:
    """The sound part of a damaged file read for this alone, a chunk at a
    time: sound_mask's count but for the outline, which needs every point
    at once - the few scrambled records with believable coordinates and a
    unit normal that it leaves out, most files none. A second pass, for a
    file the first found damaged."""
    kept = stating = 0
    handle.seek(HEADER_BYTES + COUNT_BYTES)
    left = limit
    while left is None or left > 0:
        want = _CHUNK_RECORDS if left is None else min(left, _CHUNK_RECORDS)
        records = np.fromfile(handle, dtype=RECORD, count=want)
        if not len(records):
            break
        vectors = records["vectors"]
        with np.errstate(invalid="ignore", over="ignore"):
            near = (np.abs(vectors.reshape(len(vectors), 9)) < WILD_COORDINATE).all(axis=1)
            held = np.where(near[:, None, None], vectors, 0).astype(np.float64)
            keep = near & (np.linalg.norm(np.cross(held[:, 1] - held[:, 0], held[:, 2] - held[:, 0]), axis=1) > 0)
            length = np.linalg.norm(records["normals"].astype(np.float64), axis=1)
            unit = np.abs(length - 1) < UNIT_TOLERANCE
        kept += int(keep.sum())
        stating += int((keep & unit).sum())
        if left is not None:
            left -= len(records)
    return stating if stating * 2 >= kept else kept


def _records_in(size: int) -> int:
    return max(0, size - HEADER_BYTES - COUNT_BYTES) // RECORD.itemsize


def _too_short(head: bytes, size: int) -> Verdict:
    if not size:
        return Verdict(EMPTY, "is 0 bytes")
    if not any(head):
        return Verdict(EMPTY, f"all {size:,} of its bytes are zero")
    return Verdict(EMPTY, f"is {size:,} {'byte' if size == 1 else 'bytes'}, too short to hold a triangle")


def _count(head: bytes) -> int | None:
    if len(head) < HEADER_BYTES + COUNT_BYTES:
        return None
    return int.from_bytes(head[HEADER_BYTES : HEADER_BYTES + COUNT_BYTES], "little")


# --- OBJ ---------------------------------------------------------------


class TextObj(NamedTuple):
    """What reading an OBJ found (obj_thumbnail._triangles): its vertex
    and face lines, and whether its last line, with no line end after it,
    could not be read - a file that stops partway through a line."""

    vertices: int
    faces: int
    ends_inside: bool


#: The statements an OBJ is made of, and a comment.
_OBJ_STATEMENTS = frozenset(
    b"v vt vn vp f l p g o s mg mtllib usemtl maplib usemap cstype deg bmat step curv curv2 surf parm trim hole "
    b"scrv sp end con c_interp d_interp lod shadow_obj trace_obj ctech stech bevel #".split()
)


def judge_obj(path: os.PathLike[str] | str, size: int, read: TextObj | None, vectors: np.ndarray) -> Verdict | None:
    """An OBJ, from what reading it found. One with no face at all is
    read again, for what it is instead: a file with no OBJ statement in
    it holds something else. None when that read fails."""
    if not size:
        return Verdict(EMPTY, "is 0 bytes")
    if read is not None and read.ends_inside:
        what = f"{read.vertices:,} {'vertex' if read.vertices == 1 else 'vertices'}"
        faces = f"{read.faces:,} {'face' if read.faces == 1 else 'faces'}" if read.faces else "no faces"
        return Verdict(CUT_SHORT, f"stops partway through a line, after {what} and {faces}")
    if read is None or not read.faces:
        try:
            other = _obj_without_faces(path, size)
        except OSError:
            return None
        if other is not None:
            return other
        if read is not None and read.vertices:
            what = f"{read.vertices:,} {'vertex' if read.vertices == 1 else 'vertices'}"
            return Verdict(EMPTY, f"holds {what} and no faces")
        return Verdict(EMPTY, "holds no faces")
    return damage(vectors) or SOUND


def _obj_without_faces(path: os.PathLike[str] | str, size: int) -> Verdict | None:
    """Empty when every byte is zero, holding no model when no line is an
    OBJ statement and its first bytes name no kind this tool knows - or
    None for an OBJ with statements and no face."""
    with open(path, "rb") as handle:
        head = handle.read(content_kinds.HEAD_BYTES)
        handle.seek(0)
        zero = True
        for line in handle:
            if zero and line.strip(b"\0"):
                zero = False
            words = line.split(None, 1)
            if words and (words[0] in _OBJ_STATEMENTS or words[0].startswith(b"#")):
                return None
    if zero:
        return Verdict(EMPTY, f"all {size:,} of its bytes are zero")
    if _known_otherwise(head, size, "obj") or _holds_stl(path, size):
        return SOUND
    return Verdict(NO_MODEL, "holds no OBJ statement")


# --- 3MF ---------------------------------------------------------------


def judge_3mf(path: os.PathLike[str] | str, vectors: np.ndarray | None = None, problems: int = 0) -> Verdict | None:
    """A 3MF: a zip, which stops early when it has no end record. Its
    meshes are judged when they were read to draw it - `vectors`, with
    how many parts of it were missing (`problems`): none of its triangles
    in meshes all found is empty. None when the file cannot be read."""
    try:
        with open(path, "rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            head = handle.read(content_kinds.HEAD_BYTES)
            handle.seek(max(0, size - _ZIP_END_REACH))
            tail = handle.read()
            zero = not any(head) and not any(tail) and _all_zero(handle, size)
    except OSError:
        return None
    if not size:
        return Verdict(EMPTY, "is 0 bytes")
    if zero:
        return Verdict(EMPTY, f"all {size:,} of its bytes are zero")
    if head[:4] != b"PK\x03\x04":
        if _known_otherwise(head, size, "3mf") or _holds_stl(path, size):
            return SOUND
        return Verdict(NO_MODEL, "is not a zip archive, as a 3MF is")
    if b"PK\x05\x06" not in tail:
        return Verdict(CUT_SHORT, "stops before the end of its zip archive")
    if vectors is not None:
        if not len(vectors) and not problems:
            return Verdict(EMPTY, "its meshes hold no triangles")
        return damage(vectors) or SOUND
    return SOUND


def _all_zero(handle: BinaryIO, size: int) -> bool:
    handle.seek(0)
    while True:
        block = handle.read(1 << 24)
        if not block:
            return True
        if any(block):
            return False


# --- Blender -----------------------------------------------------------
#
# A Blender file can be checked without Blender: a tail end, cut where a
# RAR volume ended and unpacked on its own, says so by its blocks.
#
# A `.blend` is a 12-byte header - `BLENDER`, the pointer size, the byte
# order, the version - and a run of blocks, each a code, a length, an old
# pointer, an SDNA index and a count, then that many bytes; DNA1 among
# them says how every other block is laid out, and ENDB ends the run. One
# saved compressed is that, as gzip (before Blender 3.0) or zstd (since),
# whose own end and checksum say when the stream stops early or has
# changed. Walking the run needs no Blender, and says what Blender would
# about a file cut short. Measured over 5,611 `.blend` files, read in four
# minutes: 5,610 walk to their end
# - every one of the 5,170 assimp draws, and the 440 it cannot, of
# versions it does not read - and one stops partway through a block, a
# file of 1,245,184 bytes whose 974th block says it holds 3.7 MB, and on
# which assimp fails with "invalid size of file block".
#
# What the walk does not see: bytes scrambled inside a block whose length
# is left alone, in a file saved uncompressed - which Blender does not
# say either; it draws them or crashes. Blender 5.0's longer header
# (`BLENDER17-01v0500`), with 64-bit block lengths, is not judged: no file
# in either library has one yet, and one is left unjudged until a real
# file can be measured.

#: gzip's and zstd's first bytes: a `.blend` saved compressed.
_GZIP = b"\x1f\x8b"
_ZSTD = b"\x28\xb5\x2f\xfd"
_BLENDER = b"BLENDER"
#: How much of a compressed file is read at a time.
_BLEND_CHUNK = 1 << 20


def judge_blend(path: os.PathLike[str] | str) -> Verdict | None:
    """A `.blend`, from its run of blocks, read for this alone: by the
    thumbnail backfill when it has drawn one (rendering/blend_thumbnail),
    by the check job and by the 3D view's first opening. None when it
    cannot be read, or begins with a header this does not know."""
    try:
        with open(path, "rb", buffering=1 << 16) as handle:
            size = os.fstat(handle.fileno()).st_size
            head = handle.read(content_kinds.HEAD_BYTES)
            if not size:
                return Verdict(EMPTY, "is 0 bytes")
            if head[:2] == _GZIP or head[:4] == _ZSTD:
                handle.seek(0)
                opened = gzip.GzipFile(fileobj=handle) if head[:2] == _GZIP else zstd.ZstdFile(handle)
                with opened as stream:
                    return _walk_blend(stream, None)
            if not head.startswith(_BLENDER):
                if not any(head) and _all_zero(handle, size):
                    return Verdict(EMPTY, f"all {size:,} of its bytes are zero")
                # Another kind its first bytes prove is the extensions
                # check's. Not _holds_stl, as the other formats ask: a
                # Blender file's own bytes - vertex arrays, runs of zeros -
                # pass for believable STL records, and so would the tail
                # end of one.
                if _known_otherwise(head, size, "blend"):
                    return SOUND
                return Verdict(NO_MODEL, "does not begin as a Blender file does")
            handle.seek(0)
            return _walk_blend(handle, size)
    except (OSError, ValueError, MemoryError):
        return None


def _walk_blend(stream: BinaryIO, size: int | None) -> Verdict | None:
    """The run of blocks, from the header to ENDB. `size` is the file's,
    for one saved uncompressed, whose blocks are stepped over rather than
    read; None for a compressed stream, read to its end so that its
    checksum is checked."""
    blocks = 0
    try:
        header = stream.read(12)
        if not header.startswith(_BLENDER):
            return Verdict(NO_MODEL, "is compressed, and what it holds is not a Blender file")
        if len(header) < 12:
            return Verdict(CUT_SHORT, "stops inside its header")
        if header[7:9] == b"17":  # Blender 5.0's header: not judged (see above)
            return None
        pointer = {b"_": 4, b"-": 8}.get(header[7:8])
        order = {b"v": "<", b"V": ">"}.get(header[8:9])
        if pointer is None or order is None or not header[9:12].isdigit():
            return None
        head_size = 16 + pointer
        dna = False
        while True:
            head = stream.read(head_size)
            if not head:
                return Verdict(CUT_SHORT, f"stops after {blocks:,} whole {_blocks(blocks)}, before its end")
            if head[:4] == b"ENDB":  # Blender writes a whole header for it; its code is the end
                break
            if not any(head):
                zeros = _zeros_to_end(stream, len(head))
                if zeros is not None:
                    return Verdict(CUT_SHORT, f"ends in {zeros:,} zero bytes, after {blocks:,} whole {_blocks(blocks)}")
            if len(head) < head_size:
                return Verdict(CUT_SHORT, f"stops partway through a block, after {blocks:,} whole {_blocks(blocks)}")
            code = head[:4]
            (length,) = struct.unpack(order + "i", head[4:8])
            if length < 0 or not code.strip(b"\0") or any(b and not 32 <= b < 127 for b in code):
                return Verdict(
                    DAMAGED, f"what follows its {blocks:,} whole {_blocks(blocks)} is not a block"
                )
            dna = dna or code == b"DNA1"
            if not _past_block(stream, size, length):
                return Verdict(CUT_SHORT, f"stops partway through a block, after {blocks:,} whole {_blocks(blocks)}")
            blocks += 1
        if size is None:  # the rest of the stream: gzip checks its checksum at its end
            while stream.read(_BLEND_CHUNK):
                pass
    except EOFError:
        return Verdict(CUT_SHORT, f"its compressed data stops partway, after {blocks:,} whole {_blocks(blocks)}")
    except (gzip.BadGzipFile, zlib.error, zstd.ZstdError):
        return Verdict(DAMAGED, f"its compressed data fails its own check, after {blocks:,} whole {_blocks(blocks)}")
    if not blocks:
        return Verdict(EMPTY, "holds a header and no blocks")
    if not dna:
        return Verdict(DAMAGED, "holds no DNA1 block, which says how its other blocks are laid out")
    return SOUND


def _past_block(stream: BinaryIO, size: int | None, length: int) -> bool:
    """Steps over a block's `length` bytes; whether the file holds them."""
    if size is not None:
        end = stream.tell() + length
        if end > size:
            return False
        stream.seek(end)
        return True
    while length:
        got = stream.read(min(length, _BLEND_CHUNK))
        if not got:
            return False
        length -= len(got)
    return True


def _zeros_to_end(stream: BinaryIO, already: int) -> int | None:
    """How many zero bytes the file ends in from here, `already` of them
    read - or None when a byte after them is not zero."""
    zeros = already
    while True:
        block = stream.read(_BLEND_CHUNK)
        if not block:
            return zeros
        if any(block):
            return None
        zeros += len(block)


def _blocks(n: int) -> str:
    return "block" if n == 1 else "blocks"


# --- shared ------------------------------------------------------------


def _known_otherwise(head: bytes, size: int, ext: str) -> bool:
    """Whether a file's first bytes name a kind this tool knows other
    than its own: the extensions check renames a picture under a model's
    name, and a model of another format under it is a model."""
    held = content_kinds.what_it_holds(head, size)
    return held is not None and held[1] != ext


def _holds_stl(path: os.PathLike[str] | str, size: int) -> bool:
    """Whether a file under another model's name is a binary STL its
    first bytes do not prove - one longer than its count, as
    `Shrike1.3mf` (Frostcraft) is by 3,200 bytes: its records are judged
    as an STL's would be, and one that holds a model is a model."""
    if size < HEADER_BYTES + COUNT_BYTES + RECORD.itemsize:
        return False
    with open(path, "rb") as handle:
        tally = _read_tally(handle)
    return tally.nonzero and not (
        tally.near < NEAR_SHARE * tally.held and tally.believable < BELIEVABLE_SHARE * tally.held
    )


def _share(part: int, whole: int) -> str:
    share = 100 * part / whole if whole else 0
    if not part:
        return "none"
    return f"{share:.1f}%" if share >= 0.1 else "under 0.1%"


def _triangles(n: int) -> str:
    return "triangle" if n == 1 else "triangles"


def _facets(n: int) -> str:
    return "facet" if n == 1 else "facets"
