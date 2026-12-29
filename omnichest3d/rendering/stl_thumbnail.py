"""STL loader for the thumbnail renderer (architecture.md,
"STL reading and thumbnails").

Only responsible for turning an STL file into an (N, 3, 3) triangle-
vertex array - the actual rendering is format-agnostic and lives in
mesh_render.py, shared with any other mesh-based loader (3MF's
mesh-render fallback).

The load is still wrapped, because a library this size contains files
that are not STLs at all - but the exception is no longer discarded.
Leading bytes decide which of the two very different stories to tell: a
PNG or an AppleDouble fork wearing a .stl suffix is NOT_A_MODEL and
nothing is wrong with this tool, while a file with no foreign signature
that numpy-stl still cannot parse is UNREADABLE and worth a human's
attention. In the first real backfill that split was 1,476 against 4.

The conclusive sniff runs BEFORE the loader, not as a fallback after
it, because a foreign file does not reliably fail. Binary STL is 80
free-form header bytes then a 4-byte triangle count, so whatever happens
to sit at bytes 80-84 decides what numpy-stl does with an image:

- Most of the library's PNGs declare 2,384,480,968 triangles and raise.
- Zeros there load cleanly as a valid STL of NO triangles.
- A small plausible number there loads as a mesh of garbage floats and
  RENDERS. Measured on the real library: 16 PNG previews in one pack
  produced 16 nonsense thumbnails this way, declaring between 17 and 735
  triangles. A wrong success is worse than a failure, not better - the
  user sees it.

Checking first also means the ~1,500 files in this library that were
never models are rejected on eight bytes instead of being parsed and
rendered. Only a CONCLUSIVE signature may pre-empt the loader: a real
STL headed "BMW chassis" starts with BMP's entire two-byte signature,
and discarding a genuine model over its exporter's name would be a far
worse trade than the one being fixed. The weaker signatures still get to
explain a load that failed on its own.
"""

from __future__ import annotations

import dataclasses
import os
import re
from pathlib import Path
from typing import BinaryIO, NamedTuple

import numpy as np
from stl import mesh as stl_mesh

from omnichest3d import content_kinds
from omnichest3d.rendering import integrity
from omnichest3d.rendering.file_kind import sniff, sniff_bytes
from omnichest3d.rendering.mesh_render import render_mesh_thumbnail
from omnichest3d.rendering.result import RenderResult, SkipReason, describe_exception

# Binary STL: 80 free-form header bytes, a 4-byte triangle count, then
# 50-byte records (numpy-stl's Mesh.dtype).
_HEADER_BYTES = 80
_COUNT_BYTES = 4
_RECORD = stl_mesh.Mesh.dtype

# Text STL. How much of the start decides that a file is one, and how
# much is read at a time: a facet is a few hundred bytes, so a block
# holds tens of thousands and the memory a read takes is a block's worth
# whatever the file's size.
_TEXT_HEAD_BYTES = 4096
_TEXT_BLOCK_BYTES = 1 << 24
# Longer than any whole facet: a block with no `endfacet` this near its
# end is cut here, and no whole facet lies across the cut.
_FACET_REACH = 1 << 16
# How far before its end, past any zero bytes it is padded with, a text
# STL's closing `endsolid` is looked for by reads_whole.
_TAIL_BYTES = 1 << 16

_TEXT_FACET = re.compile(rb"\bfacet\s+normal\b|\bendsolid\b", re.IGNORECASE)
# A number as float() reads one, its digits bounded so that one facet's
# numbers cannot hold a block's memory: 40 before the point and after it
# are more than a float32 keeps.
_NUMBER = rb"([-+]?(?:\d{1,40}(?:\.\d{0,40})?|\.\d{1,40})(?:[eE][-+]?\d{1,4})?|[-+]?(?:nan|inf(?:inity)?))"
_POINT = rb"\s+" + _NUMBER + rb"\s+" + _NUMBER + rb"\s+" + _NUMBER
_WHOLE_FACET = re.compile(
    rb"facet\s+normal" + _POINT + rb"\s+outer\s+loop" + (rb"\s+vertex" + _POINT) * 3 + rb"\s+endloop\s+endfacet\b",
    re.IGNORECASE,
)
_FACET_END = re.compile(rb"endfacet\b", re.IGNORECASE)
_SPACE = b" \t\r\n\x0b\x0c"
# The bytes no text holds: the control characters but space's, and DEL.
_NOT_TEXT = bytes(b for b in range(32) if b not in _SPACE) + b"\x7f"
# The letters of a whole facet's keywords: facet normal, outer loop, three
# vertex, endloop, endfacet.
_FACET_WORD_BYTES = len(b"facetnormalouterloop" + b"vertex" * 3 + b"endloopendfacet")


class LoadedStl(NamedTuple):
    """(N, 3, 3) triangle vertices, the (N, 3) normals the file states,
    and how many bytes of a text STL are not whole facets; what else
    reading a text STL found, for its judgement (integrity.TextStl), and
    the file's first bytes and size, for a binary one's."""

    vectors: np.ndarray
    normals: np.ndarray
    skipped: int = 0
    text: integrity.TextStl | None = None
    head: bytes = b""
    size: int = 0
    #: A text STL's facets after its first `endsolid`: of a file holding
    #: several solids, numpy-stl drew the first.
    beyond_first_solid: int = 0


class CountNoStlHas(ValueError):
    """A binary STL's header counting more triangles than any STL holds,
    over records that are not triangles: numpy-stl refused it as *File too
    large*, which none of nine such files was - three a download site's
    XML error pages of 282 to 391 bytes, five records that are no
    triangles, one an OBJ."""

    def __init__(self, count: int) -> None:
        # The count is its one argument, so the 3D view's worker hands it
        # back to the server whole: an exception is rebuilt from its args.
        super().__init__(count)
        self.count = count

    def __str__(self) -> str:
        return f"its header counts {self.count:,} triangles, more than any STL holds"


def render_stl_thumbnail(stl_path: Path, size: int, orientation: str | None = None) -> RenderResult:
    """The picture, and what the file was found to be (integrity.py):
    judged from the bytes read to draw it, also when nothing could be
    drawn. A file another kind of file's signature names, or the rule
    that renames another format (_another_format), is not marked - the
    extensions check renames it."""
    foreign = _not_a_model(stl_path, conclusive_only=True) or _another_format(stl_path)
    if foreign is not None:
        return dataclasses.replace(foreign, verdict=integrity.SOUND)

    try:
        loaded = load_stl(stl_path)
    except CountNoStlHas as e:
        verdict = _judged_unread(stl_path)
        return RenderResult.skipped(SkipReason.NO_GEOMETRY, _held_instead(stl_path, e, verdict), verdict=verdict)
    except Exception as e:  # noqa: BLE001 - any load failure is a skip, but a described one
        failed = _not_a_model(stl_path) or RenderResult.skipped(SkipReason.UNREADABLE, describe_exception(e))
        return dataclasses.replace(failed, verdict=_judged_unread(stl_path))

    verdict = _judged(stl_path, loaded)
    result = render_mesh_thumbnail(loaded.vectors, size, orientation, stated_normals=loaded.normals)
    if loaded.skipped:
        skipped = f"skipped {loaded.skipped:,} bytes that are not whole facets"
        if result.image is not None:
            result = RenderResult.rendered(result.image, _joined(result.note, skipped))
        else:
            result = RenderResult.skipped(result.reason, _joined(result.detail, skipped))
    return dataclasses.replace(result, verdict=verdict)


def _another_format(stl_path: Path) -> RenderResult | None:
    """A RenderResult naming the format the rule that renames finds in the
    file (content_kinds.called_for) where file_kind's signatures said
    nothing - an OBJ, a gcode file - or None. A model of another format is
    one this reader cannot read, rather than a file that is no model:
    `Ki-Adi-Mundi1.2_fixed.stl`, a ZBrush OBJ, was refused as *File too
    large* and marked damaged."""
    try:
        head = content_kinds.read_head(stl_path)
        size = os.stat(stl_path).st_size
    except OSError:
        return None
    if content_kinds.called_for(stl_path.name, head, size, stl_path) is None:
        return None
    kind, _ext, words = content_kinds.what_it_holds(head, size, stl_path)
    if kind == content_kinds.MODEL:
        return RenderResult.skipped(SkipReason.UNREADABLE, f"{words}, not an STL")
    bare = words.removeprefix("an ").removeprefix("a ")
    return RenderResult.skipped(SkipReason.NOT_A_MODEL, f"{bare} with a .stl extension")


#: How much of a text file a refusal quotes.
_QUOTED_CHARACTERS = 100


def _held_instead(stl_path: Path, refused: CountNoStlHas, verdict: integrity.Verdict | None) -> str:
    """What a file whose header counts more triangles than any STL holds
    holds instead: text, quoted from its start, so an error page says what
    it is; or the verdict on its records, the words its Corrupted mark
    has; or the count."""
    try:
        with stl_path.open("rb") as handle:
            head = handle.read(_TEXT_HEAD_BYTES)
    except OSError:
        head = b""
    words = " ".join(_as_text(head.removeprefix(content_kinds.BYTE_ORDER_MARK)).split())
    if words:
        if len(words) > _QUOTED_CHARACTERS:
            words = words[:_QUOTED_CHARACTERS].rstrip() + "…"
        return f"text, not an STL: it begins “{words}”"
    if verdict is not None and verdict.corrupted:
        return verdict.describe()
    return str(refused)


def _as_text(data: bytes) -> str:
    """`data` as text, or "" when it is not: a control byte but blank
    space, or no UTF-8 - but for a character the head's end cut in two."""
    if len(data.translate(None, _NOT_TEXT)) != len(data):
        return ""
    for cut in range(4):
        try:
            return data[: len(data) - cut].decode("utf-8")
        except UnicodeDecodeError:
            continue
    return ""


def _judged(stl_path: Path, loaded: LoadedStl) -> integrity.Verdict | None:
    """A loaded STL's verdict: a text one's from what reading it found, a
    binary one's from its records - or, where they are not all the file
    holds, from reading it again. None when the judgement fails: the
    picture is never lost over it."""
    try:
        if loaded.text is not None:
            return integrity.judge_text_stl(loaded.text, loaded.vectors, loaded.normals)
        verdict = integrity.judge_binary_stl(loaded.head, loaded.size, loaded.normals, loaded.vectors)
        return verdict if verdict is not None else integrity.judge_unread_stl(stl_path)
    except Exception:  # noqa: BLE001 - a verdict is never worth a thumbnail
        return None


def _judged_unread(stl_path: Path) -> integrity.Verdict | None:
    """The verdict on an STL its reader raised on, read as binary
    records. A text STL - `solid` after any byte-order mark - is not
    judged so: our text reader takes any bytes, so what raised was not
    the file, and a reader's failure is not a mark."""
    try:
        with stl_path.open("rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            head = handle.read(_TEXT_HEAD_BYTES)
            if _is_text(head, size):
                return None
            return integrity.judge_stl_file(handle, size, head)
    except Exception:  # noqa: BLE001 - not judged, as a file that cannot be read
        return None


class StlReading(NamedTuple):
    """What the check job reads of an STL, drawing nothing: its verdict,
    None when it could not be judged; whether it is a binary STL holding
    believable records past its header's count; and whether it is a text
    STL holding facets after its first solid. A thumbnail drawn before
    those fixes shows part of either."""

    verdict: integrity.Verdict | None
    past_count: bool = False
    several_solids: bool = False


def read_stl_for_its_verdict(stl_path: Path) -> StlReading:
    """The verdict render_stl_thumbnail makes, without drawing. A binary
    STL is read a chunk of records at a time (integrity.read_stl_file),
    so a file of any size is judged in bounded memory; a text STL is read
    for its whole facets, as it is to draw it."""
    try:
        if _not_a_model(stl_path, conclusive_only=True) is not None or _another_format(stl_path) is not None:
            return StlReading(integrity.SOUND)
        with stl_path.open("rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            head = handle.read(_TEXT_HEAD_BYTES)
            if not _is_text(head, size):
                records = integrity.read_stl_file(handle, size, head)
                return StlReading(records.verdict, past_count=records.past_count)
            handle.seek(0)
            loaded = _read_text(handle)._replace(head=head, size=size)
    except Exception:  # noqa: BLE001 - a file that cannot be read is not judged
        return StlReading(None)
    return StlReading(_judged(stl_path, loaded), several_solids=loaded.beyond_first_solid > 0)


def load_stl(stl_path: Path) -> LoadedStl:
    """The file's triangles - or an exception.

    The STATED normals, not numpy-stl's: `calculate_normals=False` keeps
    what the file says, which is how mesh_render tells a damaged file's
    sound records from its scrambled ones. Its own would be cross
    products of the vertices, unnormalised, and nothing here shades with
    them - VTK computes its own - so not computing them also saves a
    pass over every triangle.

    Two kinds of file are read here rather than by numpy-stl, which drew
    nothing from either:

    - **A text STL** is read for its whole facets, wherever they are.
      numpy-stl's text reader gives up at the first line it does not
      expect - a file ending without `endsolid`, ending inside a facet,
      or holding a block of other bytes - and then reads the text as
      binary, taking four letters for a count of up to 2 billion. It
      also stops at the first `endsolid`, so of a file holding several
      solids it drew the first.
    - **A binary STL whose header counts 0** before whole records is
      read by its size: numpy-stl believes the count and reads none. A
      Chitubox export was one.

    Nor is a binary STL whose header counts other than the whole records
    its size holds (_beyond_the_count): numpy-stl believes a count short
    of them and draws part of the model, and refuses one over 10^8.

    Anything else is numpy-stl's, as before."""
    with stl_path.open("rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        head = handle.read(_TEXT_HEAD_BYTES)
        if _is_text(head, size):
            handle.seek(0)
            return _read_text(handle)._replace(head=head, size=size)
        if _counts_none_before_whole_records(head, size):
            handle.seek(_HEADER_BYTES + _COUNT_BYTES)
            records = np.fromfile(handle, dtype=_RECORD)
            return LoadedStl(records["vectors"], records["normals"], head=head, size=size)
        records = _beyond_the_count(handle, head, size)
        if records is not None:
            return LoadedStl(records["vectors"], records["normals"], head=head, size=size)
        count = _binary_count(head)
        if count is not None and count > integrity.CREDIBLE_COUNT:
            raise CountNoStlHas(count)
        handle.seek(0)
        mesh = stl_mesh.Mesh.from_file(str(stl_path), fh=handle, calculate_normals=False)
    return LoadedStl(mesh.vectors, mesh.normals, head=head, size=size)


def reads_whole(stl_path: Path) -> bool:
    """Whether the file is a whole STL as this reader reads it: the one answer to
    "is this STL whole", which the intake pre-check asks of a loose STL download.
    Its own rule disagreed with the reader in five ways and held each kind of
    sound file as a download that stops early, for good.

    - **A text STL** (_is_text: after any byte-order mark and blank
      space, any case) is whole when `endsolid`, any case, follows its
      last facet within its last 64 KB - past any zero bytes after it, a
      writer's padding, as the judge reads it (integrity.judge_text_stl).
      A solid's name takes no part.
    - **A binary STL** is whole when every record its header counts is there: then
      a trailer shorter than a record (a writer's newline) is nothing, and more
      whole records than it counts are read too. Fewer than it counts is a
      download cut short - but for a file that ends on a whole record, short of
      its count by up to integrity.COUNT_SLACK, none of its records scrambled: an
      exporter's miscount, as the judge reads it. A part-record after more than it
      counts is one cut mid-record when the records past the count are believable,
      as a sound file's are - and when they are not, something else written after
      a whole model, which the reader leaves out (`C-001.stl`, a text STL after
      it). A count no STL has (integrity.CREDIBLE_COUNT) proves nothing, and is
      not whole.
    - **A file whose first bytes say it is something else** - a picture,
      a zip - is no whole STL, whatever its bytes at offset 80 happen to
      count: the reader passes it over (_not_a_model), told here from the
      first bytes already read."""
    with stl_path.open("rb", buffering=0) as handle:
        size = os.fstat(handle.fileno()).st_size
        head = handle.read(_TEXT_HEAD_BYTES)
        if sniff_bytes(head, conclusive_only=True) is not None:
            return False
        if _is_text(head, size):
            return _text_closed(handle, size)
    count = _binary_count(head)
    if count is None or count > integrity.CREDIBLE_COUNT or size < _binary_size(0):
        return False
    whole, part = divmod(size - _binary_size(0), _RECORD.itemsize)
    if size < _binary_size(count):
        if not integrity.counted_a_few_over(size, count, whole):
            return False
        # A header counting a few more than the whole records the file
        # holds is an exporter's miscount when none of them is
        # scrambled: whole as the judge says so.
        with stl_path.open("rb") as handle:
            return integrity.read_stl_file(handle, size, head).verdict.kind != integrity.CUT_SHORT
    if whole == count or part == 0:
        return True
    with stl_path.open("rb") as handle:
        return not integrity.read_stl_file(handle, size, head).past_count


def _text_closed(handle: BinaryIO, size: int) -> bool:
    """Whether `endsolid` follows the last facet in a text STL's last
    _TAIL_BYTES, past any zero bytes it ends in."""
    end = size
    while end > 0:
        start = max(0, end - _TAIL_BYTES)
        handle.seek(start)
        tail = handle.read(end - start).rstrip(b"\0")
        if tail:
            break
        end = start
    else:
        return False
    words = _without_solid_names(tail.lower())
    closing = words.rfind(b"endsolid")
    return closing != -1 and closing > words.rfind(b"facet")


def _is_text(head: bytes, size: int) -> bool:
    """A text STL: `solid`, after any byte-order mark and blank space
    (content_kinds.text_start), then a facet or `endsolid` in its first
    bytes - or, when those are all preamble (a whole _TEXT_HEAD_BYTES of
    a longer file), nothing in them but text. Not when the size is
    exactly what a binary header's count says, which a binary STL whose
    free-form header opens with the same words is; a binary STL's
    records are never text for 4 KB. A file shorter than that, holding
    neither, is not one: the word `solid` alone is no model."""
    if not content_kinds.opens_as_text_stl(head):
        return False
    if not _TEXT_FACET.search(head) and not _all_preamble(head):
        return False
    return _binary_count(head) is None or size != _binary_size(_binary_count(head))


def is_text_stl(stl_path: Path) -> bool:
    """Whether the file is a text STL, from its first bytes and its size:
    what the thumbnail backfill weighs one by before drawing it, a text
    STL holding about a fifth of the triangles a binary one of its size
    does. False for a file that cannot be read."""
    try:
        with stl_path.open("rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            head = handle.read(_TEXT_HEAD_BYTES)
    except OSError:
        return False
    return _is_text(head, size)


def _all_preamble(head: bytes) -> bool:
    """A whole head's worth of text and nothing else: the file goes on
    past it, and a long comment before the first facet fills it."""
    return len(head) == _TEXT_HEAD_BYTES and len(head.translate(None, _NOT_TEXT)) == len(head)


def _counts_none_before_whole_records(head: bytes, size: int) -> bool:
    return _binary_count(head) == 0 and size > _binary_size(0) and (size - _binary_size(0)) % _RECORD.itemsize == 0


def _beyond_the_count(handle: BinaryIO, head: bytes, size: int) -> np.ndarray | None:
    """The records of a binary STL whose header counts other than the
    whole records its size holds, read by its size - or None for a count
    numpy-stl is to read by.

    - **Fewer counted than held**: 70 of 47,290 binary STLs sampled
      across Models hold whole records after the ones their header
      counts, and in 68 - every one headed `COLOR=… MATERIAL=…` - 98.6%
      to 100% of those records are sound triangles. numpy-stl drew the
      count: `PreSupported_FDM_PackSaddle_Tail_Trunk.stl` from 645,418
      of 13,210,655, `Faun33.stl` a fifth. Every record is read when at
      least half of those past the count are believable
      (integrity.believable_share); the other two files hold about 1%,
      a ZBrush document named `.stl` and `C-001.stl`, a sound binary STL
      with a text STL after it, and keep their count.
    - **More counted than held, over 10^8**: no STL holds that many - a
      5 GB file - so it is no count. Six Nature Tiles STLs open with a
      Windows manifest or a signature block, which took the count with
      it (1.6 to 3.5 billion), and are 98-99.9% sound records after it;
      numpy-stl refused them (*File too large*), and they are drawn from
      their sound part - when at least half their records are
      believable, so that a file of something else fails as before
      rather than being drawn as shards. A file counting more than it
      holds, and fewer than that, is cut short, and numpy-stl reads what
      it holds."""
    count = _binary_count(head)
    if count is None or size < _binary_size(0):
        return None
    whole = (size - _binary_size(0)) // _RECORD.itemsize
    if not whole or count == whole or whole < count <= integrity.CREDIBLE_COUNT:
        return None
    handle.seek(_HEADER_BYTES + _COUNT_BYTES)
    records = np.fromfile(handle, dtype=_RECORD, count=whole)
    judged = records[count:] if count < whole else records
    if integrity.believable_share(judged) >= integrity.PAST_COUNT_SHARE:
        return records
    # Not triangles: a count short of them is read as numpy-stl reads it,
    # and one no STL has fails as it always did - a file of something
    # else must not be drawn as shards.
    return records[:count].copy() if count < whole else None


def _binary_count(head: bytes) -> int | None:
    if len(head) < _HEADER_BYTES + _COUNT_BYTES:
        return None
    return int.from_bytes(head[_HEADER_BYTES : _HEADER_BYTES + _COUNT_BYTES], "little")


def _binary_size(count: int) -> int:
    return _HEADER_BYTES + _COUNT_BYTES + _RECORD.itemsize * count


def _read_text(handle: BinaryIO) -> LoadedStl:
    """Every whole facet, a block at a time, and how many bytes other
    than space and the `solid` lines are in none of them - with what its
    judgement needs (integrity.TextStl): how many facets began, the bytes
    that are not text, the zero bytes it ends in, whether it ends inside
    a facet, and whether an `endsolid` follows its last.

    A block is cut after its last `endfacet`, and what follows is read
    with the next block; where none is near the end, the cut is
    _FACET_REACH from it. Nothing between facets stops the read, so a
    damaged file's sound part is drawn, as a binary one's is."""
    facets: list[np.ndarray] = []
    skipped = begun = not_text = zero_tail = beyond = 0
    inside = closed = ended = False
    carried = b""
    first = True
    while True:
        block = handle.read(_TEXT_BLOCK_BYTES)
        if first:
            block, first = block.removeprefix(content_kinds.BYTE_ORDER_MARK), False
        data = carried + block
        cut = len(data) if not block else _cut(data)
        data, carried = data[:cut], data[cut:]
        found = _WHOLE_FACET.findall(data)
        numbers = np.array(found, dtype=np.bytes_) if found else np.zeros((0, 12), dtype=np.bytes_)
        facets.append(numbers.astype(np.float64).astype(np.float32))
        lowered = data.lower()
        skipped += _other_bytes(data, lowered, numbers)
        # The keywords are counted with the solids' names blanked: a solid
        # named `facetted_thing` began no facet.
        words = _without_solid_names(lowered)
        begun += words.count(b"facet") - words.count(b"endfacet")
        not_text += len(data) - len(data.translate(None, _NOT_TEXT))
        zeros = len(data) - len(data.rstrip(b"\0"))
        zero_tail = zero_tail + zeros if zeros == len(data) else zeros
        inside = _still_inside(words, inside)
        closed = _closed(words, closed)
        if ended:
            beyond += words.count(b"endfacet")
        elif (first_end := words.find(b"endsolid")) != -1:
            ended = True
            beyond += words.count(b"endfacet", first_end)
        if not block:
            break
    every = np.concatenate(facets)
    text = integrity.TextStl(
        whole=len(every),
        begun=begun,
        not_text=max(0, not_text - zero_tail),
        zero_tail=zero_tail,
        ends_inside=inside,
        closed=closed,
        skipped=skipped,
    )
    return LoadedStl(every[:, 3:].reshape(-1, 3, 3), every[:, :3], skipped, text, beyond_first_solid=beyond)


def _without_solid_names(lowered: bytes) -> bytes:
    """`lowered` with the name on each `solid` and `endsolid` line blanked,
    byte for byte, so that the facet keywords are counted only where they
    are keywords. A line is a solid's only when nothing but blank space
    comes before the word on it."""
    at = lowered.find(b"solid")
    if at == -1:
        return lowered
    out = bytearray(lowered)
    while at != -1:
        keyword = at - 3 if lowered[max(0, at - 3) : at] == b"end" else at
        line = max(lowered.rfind(b"\n", 0, keyword), lowered.rfind(b"\r", 0, keyword)) + 1
        ends = [end for end in (lowered.find(b"\n", at), lowered.find(b"\r", at)) if end != -1]
        stop = min(ends) if ends else len(lowered)
        if not lowered[line:keyword].strip(_SPACE):
            out[at + 5 : stop] = b" " * (stop - at - 5)
        at = lowered.find(b"solid", stop)
    return bytes(out)


def _cut(data: bytes) -> int:
    """Where a block ends: after its last `endfacet` - not one in a solid's
    name, which would split that line - or _FACET_REACH from its end when
    none is near."""
    reach = max(0, len(data) - _FACET_REACH)
    ends = list(_FACET_END.finditer(data, reach))
    for match in reversed(ends):
        if not _on_a_solid_line(data, match.start()):
            return match.end()
    return reach


def _on_a_solid_line(data: bytes, at: int) -> bool:
    """Whether the line holding `at` is a `solid` or `endsolid` line."""
    line = max(data.rfind(b"\n", 0, at), data.rfind(b"\r", 0, at)) + 1
    start = data[line:at].lstrip(_SPACE)[:8].lower()
    return start.startswith((b"solid", b"endsolid"))


def _still_inside(lowered: bytes, was: bool) -> bool:
    """Whether the text so far ends inside a facet: one began after the
    last `endfacet`, and no `endsolid` follows it."""
    last = lowered.rfind(b"facet")
    if last == -1:
        return was and b"endsolid" not in lowered
    if lowered[max(0, last - 3) : last] == b"end":
        return False
    return lowered.find(b"endsolid", last) == -1


def _closed(lowered: bytes, was: bool) -> bool:
    """Whether an `endsolid` follows the last facet so far."""
    solid_end, facet = lowered.rfind(b"endsolid"), lowered.rfind(b"facet")
    if solid_end == -1 and facet == -1:
        return was
    return solid_end > facet


def _other_bytes(data: bytes, lowered: bytes, numbers: np.ndarray) -> int:
    """The bytes of `data` that are not space, a `solid` line, or a whole
    facet's words and numbers."""
    printed = len(data.translate(None, _SPACE))
    in_facets = numbers.shape[0] * _FACET_WORD_BYTES + int(np.char.str_len(numbers).sum())
    return max(0, printed - in_facets - _solid_line_bytes(data, lowered))


def _solid_line_bytes(data: bytes, lowered: bytes) -> int:
    """The printed bytes of the `solid` and `endsolid` lines - a plain
    search, which a case-blind pattern over the whole block is not."""
    total = 0
    at = lowered.find(b"solid")
    while at != -1:
        start = at - 3 if lowered[max(0, at - 3) : at] == b"end" else at
        ends = [end for end in (lowered.find(b"\n", at), lowered.find(b"\r", at)) if end != -1]
        stop = min(ends) if ends else len(data)
        total += len(data[start:stop].translate(None, _SPACE))
        at = lowered.find(b"solid", stop)
    return total


def _joined(first: str, second: str) -> str:
    return "; ".join(part for part in (first, second) if part)


def load_stl_vectors(stl_path: Path) -> np.ndarray:
    """(N, 3, 3): N triangles, 3 vertices, xyz - or an exception.

    Shared with the 3D viewer's mesh route (webui/mesh_export.py), which
    converts every STL that is not a binary one of exactly its count
    through this, so the thumbnail and the 3D view can never disagree
    about what a file contains: a damaged file's sound part, as the
    thumbnail draws it, and not the scrambled records that would frame
    the view on a speck. A file read by its size, past its header's
    count, opens with every record."""
    loaded = load_stl(stl_path)
    mask = integrity.sound_mask(loaded.vectors, loaded.normals)
    return loaded.vectors if mask is None else loaded.vectors[mask]


def _not_a_model(stl_path: Path, conclusive_only: bool = False) -> RenderResult | None:
    """A RenderResult naming what the file really is, or None when the
    leading bytes give no evidence it is anything but an STL."""
    kind = sniff(stl_path, conclusive_only)
    if kind is None:
        return None
    return RenderResult.skipped(SkipReason.NOT_A_MODEL, f"{kind} with a .stl extension")
