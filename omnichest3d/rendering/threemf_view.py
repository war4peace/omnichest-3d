"""A `.3mf`'s triangles as the 3D view draws them: each with the filament it
is printed in and the plate it is on.

The geometry is threemf_mesh's, which the thumbnails draw too. What a
slicer project adds is project_colours': the filament of each part, and
the plates. A triangle's filament is the one painted on it, else its
part's, else its object's, else the first, as the slicers have it.

**A painted triangle can be split** (`_pieces`): a brush's edge runs through
it, and the slicer halves its sides, piece by piece, until each piece is one
color. The view is sent the pieces, which is what a model grows by.

**Helper shapes are left out**: a cut-out, a modifier, a support blocker or
enforcer is never printed as a shape. So they are of the copy downloaded
upright, which `load_3mf_printed` reads: there a cut-out would be a solid
part. The thumbnails draw as they did. A file that would leave nothing to
draw is drawn whole.

**The mark** beside each triangle is two bytes, the two a binary STL keeps
for a triangle's attributes (webui/mesh_export.py): the filament in the low
one, the plate in the high one, 0 for none. The colors themselves are the
page's, from the database, so a change of color asks for no new mesh.

**The layer** is a third byte (`_layers`). Two parts of an object can lie in
the same place, as a sheet and the pieces let into it do, and the slicer
prints the later one there. Where both end in one plane, the view would draw
now one and now the other, so it is told which part lies over which.

A file that is no slicer project, or whose settings or paint cannot be read,
has no marks and is drawn in gray, never refused.
"""

from __future__ import annotations

import os
import zipfile
from pathlib import Path

import numpy as np

from omnichest3d.rendering import project_colours, threemf_mesh

#: What fits a byte of the mark.
_MOST = 255


class _BadCode(ValueError):
    """A paint code that ends early or is no hex."""


#: Two parts lie in the same place when they share more than this, in
#: millimeters, along every axis. Parts that only touch share a wall, whose
#: two sides face apart, so neither hides the other.
_SHARED = 1e-3


def load_3mf_view(threemf_path: Path) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """The triangles, (N, 3, 3) in 32 bits, and the mark and the layer of
    each. Raises ValueError, as load_3mf_vectors does, when there is nothing
    to draw."""
    return _load(threemf_path, split=True)


def load_3mf_printed(threemf_path: Path) -> np.ndarray:
    """The triangles of the shapes that are printed, painted ones whole as
    the file has them. Raises as load_3mf_view does."""
    return _load(threemf_path, split=False)[0]


def _load(threemf_path: Path, *, split: bool) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    with zipfile.ZipFile(threemf_path) as archive:
        # Every core: somebody waits for this mesh, and only one is made at a time.
        found, problems = threemf_mesh.placements(archive, cores=os.process_cpu_count() or 1)
        project = project_colours.project_parts(archive)
    pieces: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    drawn = [_drawn(placement, project, pieces, helpers=False, split=split) for placement in found]
    if not any(len(vectors) for vectors, _marks, _parts in drawn):
        drawn = [_drawn(placement, project, pieces, helpers=True, split=split) for placement in found]
    if not any(len(vectors) for vectors, _marks, _parts in drawn):
        raise ValueError("; ".join(problems) if problems else "no geometry in the 3MF")
    layers = _layers([(placement.item_id, placement.instance) for placement in found], drawn)
    vectors, marks, _parts = (np.concatenate(every) for every in zip(*drawn, strict=True))
    return vectors, marks, layers


def _layers(
    objects: list[tuple[str, int]], drawn: list[tuple[np.ndarray, np.ndarray, np.ndarray]]
) -> np.ndarray:
    """The layer of each triangle: its part's, which is one above every
    earlier part of the same object that lies in the same place in another
    filament, else 0. The slicers cut the later part out of the earlier one
    (PrusaSlicer's and Bambu Studio's `slices_to_regions`). Parts are
    compared by their boxes, so one can be a layer up for nothing, which
    draws the same."""
    layers = [np.zeros(len(vectors), dtype=np.uint8) for vectors, _marks, _parts in drawn]
    earlier: dict[tuple[str, int], list[tuple[np.ndarray, np.ndarray, int, int]]] = {}
    for thing, (vectors, marks, parts), own in zip(objects, drawn, layers, strict=True):
        before = earlier.setdefault(thing, [])
        # A part at a time, whole: a mask for each would read a mesh of many
        # parts as often as it has parts.
        for mine in _each_part(parts):
            corners = vectors[mine]
            # An axis at a time: numpy is many times as fast at it as at all
            # three at once.
            low = np.array([corners[:, :, axis].min() for axis in range(3)])
            high = np.array([corners[:, :, axis].max() for axis in range(3)])
            filaments_here = marks[mine] & _MOST
            filament = int(filaments_here[0])
            if filaments_here.min() != filaments_here.max():
                filament = -1  # painted in several
            layer = 0
            if before:
                lows, highs, filaments, theirs = (np.array(every) for every in zip(*before, strict=True))
                shared = (np.minimum(highs, high) - np.maximum(lows, low) > _SHARED).all(axis=1)
                under = theirs[shared & ((filaments != filament) | (filaments < 0))]
                layer = min(int(under.max()) + 1, _MOST) if len(under) else 0
            before.append((low, high, filament, layer))
            own[mine] = layer
    return np.concatenate(layers)


def _each_part(parts: np.ndarray) -> list[slice] | list[np.ndarray]:
    """What picks each part's triangles, by the parts' numbers. A Bambu
    project's mesh is one part, and so is a file's that is no project."""
    if not len(parts):
        return []
    if parts.min() == parts.max():
        return [slice(None)]
    order = np.argsort(parts, kind="stable")
    return np.split(order, np.flatnonzero(np.diff(parts[order])) + 1)


def _drawn(
    placement: threemf_mesh.Placement,
    project: project_colours.ProjectParts | None,
    pieces: dict[str, tuple[np.ndarray, np.ndarray]],
    *,
    helpers: bool,
    split: bool,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """One placed mesh, its marks and the part each triangle is of, its
    painted triangles in pieces, or as they are and in their part's filament
    when `split` is off."""
    vectors = threemf_mesh.placed(placement, np.float32)
    if project is None or not len(vectors):
        return vectors, np.zeros(len(vectors), dtype=np.uint16), np.zeros(len(vectors), dtype=np.int32)
    item = _id(placement.item_id)
    thing = project.objects.get(item, project_colours._Object(0))
    filaments, parts, kept = _own_filaments(placement, thing, len(vectors), bambu=project.bambu)
    if helpers:
        kept[:] = True
    if split:
        vectors, filaments, parts = _painted(placement.mesh, vectors, filaments, parts, kept, pieces)
    elif not kept.all():
        vectors, filaments, parts = vectors[kept], filaments[kept], parts[kept]
    plate = project.plate_of.get((item, placement.instance), 0)
    marks = filaments.astype(np.uint16) | np.uint16((plate if plate <= _MOST else 0) << 8)
    return vectors, marks, parts


def _own_filaments(
    placement: threemf_mesh.Placement, thing: project_colours._Object, count: int, *, bambu: bool
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """The filament of each triangle before any paint, its part, counted in
    the file's order, and whether the view draws it."""
    own = thing.filament or 1
    parts = np.zeros(count, dtype=np.int32)
    kept = np.ones(count, dtype=bool)
    if bambu:
        # A component is a part, by its id. An object that holds its mesh
        # itself has one part, whatever its id.
        only = list(thing.parts.values())
        if placement.part_id is not None:
            part = thing.parts.get(_id(placement.part_id))
            kept[:] = _id(placement.part_id) not in thing.helpers
        else:
            part = only[0] if len(only) == 1 and not only[0].modifier else None
        filament = _byte((part.filament if part is not None else 0) or own)
        return np.full(count, filament, dtype=np.uint8), parts, kept
    filaments = np.full(count, _byte(own), dtype=np.uint8)
    for number, part in enumerate(thing.parts.values(), start=1):
        parts[part.first : part.last + 1] = number
        if not part.modifier and part.filament:
            filaments[part.first : part.last + 1] = _byte(part.filament)
    for first, last in thing.helper_triangles:
        kept[first : last + 1] = False
    return filaments, parts, kept


def _painted(
    mesh: threemf_mesh.Mesh,
    vectors: np.ndarray,
    filaments: np.ndarray,
    parts: np.ndarray,
    kept: np.ndarray,
    pieces: dict[str, tuple[np.ndarray, np.ndarray]],
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """The triangles kept, painted: one painted whole takes its filament,
    and one that is split gives its pieces, after the rest."""
    more_vectors, more_filaments, more_parts = [], [], []
    drawn = kept[mesh.painted]
    painted, codes = mesh.painted[drawn], mesh.codes[drawn]
    order = np.argsort(codes, kind="stable")
    painted, codes = painted[order], codes[order]
    for group in np.split(np.arange(len(codes)), np.flatnonzero(np.diff(codes)) + 1) if len(codes) else ():
        code = mesh.code_texts[codes[group[0]]]
        if code not in pieces:
            pieces[code] = _pieces(code)
        corners, states = pieces[code]
        triangles = painted[group]
        if len(states) == 1:
            if states[0]:
                filaments[triangles] = states[0]
            continue
        # Each piece's corner is a mix of the triangle's own three.
        split = np.einsum("pcv,tvd->tpcd", corners, vectors[triangles])
        own = filaments[triangles][:, None]
        more_vectors.append(split.reshape(-1, 3, 3))
        more_filaments.append(np.where(states[None, :] == 0, own, states[None, :]).reshape(-1))
        more_parts.append(np.repeat(parts[triangles], len(states)))
        kept[triangles] = False
    if not kept.all():
        vectors, filaments, parts = vectors[kept], filaments[kept], parts[kept]
    if more_vectors:
        vectors = np.concatenate([vectors, *more_vectors])
        filaments = np.concatenate([filaments, *more_filaments])
        parts = np.concatenate([parts, *more_parts])
    return vectors.astype(np.float32, copy=False), filaments.astype(np.uint8, copy=False), parts


def _pieces(code: str) -> tuple[np.ndarray, np.ndarray]:
    """A painted triangle's pieces: (P, 3, 3), each corner as its shares of
    the triangle's three, and the filament of each, 0 for the part's own. A
    code that cannot be read is one piece in the part's own filament."""
    try:
        corners, states = _split(code)
    except _BadCode:
        corners, states = [_WHOLE], [0]
    return np.array(corners, dtype=np.float32), np.array(states, dtype=np.uint8)


_Corner = tuple[float, float, float]
_WHOLE: tuple[_Corner, _Corner, _Corner] = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))


def _split(code: str) -> tuple[list[tuple[_Corner, _Corner, _Corner]], list[int]]:
    """The slicers' TriangleSelector::deserialize and perform_split
    (PrusaSlicer, Bambu Studio, OrcaSlicer): the code's hex digits from the
    last to the first, a triangle's low two bits the number of its sides
    that are halved. Halved sides make one piece more than there are of
    them, counted from the special side in the high two bits, and the pieces
    follow in the code last first. project_colours._states reads the same
    code for its filaments alone."""
    try:
        digits = [int(c, 16) for c in reversed(code)]
    except ValueError:
        raise _BadCode(code[:40]) from None
    at = 0

    def digit() -> int:
        nonlocal at
        if at >= len(digits):
            raise _BadCode(code[:40])
        at += 1
        return digits[at - 1]

    corners, states = [], []
    waiting = [_WHOLE]
    while waiting:
        triangle = waiting.pop()
        read = digit()
        sides, high = read & 0b11, read >> 2
        if sides == 0:
            state = high
            if high == 0b11:
                more = digit()
                state += more
                while more == 15:
                    more = digit()
                    state += more
            corners.append(triangle)
            states.append(_byte(state))
            continue
        special = high if sides < 3 else 0
        a, b, c = (triangle[(special + step) % 3] for step in range(3))
        # Put on in the order they are made, so the last is read first.
        if sides == 1:
            bc = _middle(b, c)
            waiting += [(a, b, bc), (bc, c, a)]
        elif sides == 2:
            ab, ca = _middle(a, b), _middle(c, a)
            waiting += [(a, ab, ca), (ab, b, ca), (b, c, ca)]
        else:
            ab, bc, ca = _middle(a, b), _middle(b, c), _middle(c, a)
            waiting += [(a, ab, ca), (ab, b, bc), (bc, c, ca), (ab, bc, ca)]
    return corners, states


def _middle(one: _Corner, other: _Corner) -> _Corner:
    return ((one[0] + other[0]) / 2, (one[1] + other[1]) / 2, (one[2] + other[2]) / 2)


def _byte(filament: int) -> int:
    return filament if 0 <= filament <= _MOST else 0


def _id(text: str) -> int:
    """An object's id as the project's own files number it."""
    return int(text) if text.isdigit() else -1
