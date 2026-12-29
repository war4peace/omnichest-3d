"""The 24 axis-aligned orientations of a model, and the maths for turning
one.

Some models are authored the wrong way up - Jan_Snow_body_part_1.stl is
stored on its side - and an admin can correct that per model in the 3D
preview. The correction is DB-only metadata: it never touches the file on
disk, only what the library draws.

This module is the ONE source of truth for that correction, shared by the
thumbnail renderer (rendering/mesh_render.render_mesh_thumbnail) and,
mirrored in a handful of lines, by the browser (webui/static/viewer.js).
Both must apply the identical rotation to the identical geometry, or the
picture and the 3D view would disagree - the one thing the viewer must
never do - so the maths lives here once and is pinned by a test.

Representation: a 3x3 signed-permutation matrix of ints (one +/-1 per row
and column, determinant +1 - a proper rotation, no reflections), stored
as nine ints row-major, comma-separated ("1,0,0,0,0,-1,0,1,0"). NULL in
the database means identity, so existing rows need no backfill. A matrix
rather than a 0-23 index precisely so there is no lookup table to drift
between Python and JavaScript.

Convention: M maps a COLUMN vector, v' = M v. numpy holds vertices as row
vectors, so it applies M as `v @ M.T`; three.js builds the same nine ints
into a Matrix4 and applies it as `v' = M v`. The two therefore rotate a
vertex identically - the invariant the both-sides test asserts.

numpy only in here, deliberately: no VTK, no FastAPI, so every branch is
tested without a renderer or a server.
"""

from __future__ import annotations

import numpy as np

#: The identity rotation. A model with this orientation is stored as NULL
#: rather than as a code (canonical_or_none turns identity into None), so
#: existing rows need no backfill.
IDENTITY = np.eye(3, dtype=int)

# The three world-axis quarter turns (+90 degrees, right-handed). Each
# maps a column vector: Rx sends y->z and z->-y, and so on. These are the
# generators of the whole group and the turns the viewer's buttons make.
_RX = np.array([[1, 0, 0], [0, 0, -1], [0, 1, 0]], dtype=int)
_RY = np.array([[0, 0, 1], [0, 1, 0], [-1, 0, 0]], dtype=int)
_RZ = np.array([[0, -1, 0], [1, 0, 0], [0, 0, 1]], dtype=int)

#: The turn each button makes, by world axis. Pre-multiplied onto the
#: current matrix (M <- R. M), which is a turn about the FIXED axis
#: rather than the model's already-rotated one.
TURNS = {"x": _RX, "y": _RY, "z": _RZ}


def to_code(matrix: np.ndarray) -> str:
    """The nine ints row-major, comma-separated. The inverse of from_code."""
    return ",".join(str(int(v)) for v in np.asarray(matrix).reshape(9))


def from_code(code: str) -> np.ndarray:
    """Parse a code back to a 3x3 int matrix. Raises ValueError on
    anything that is not nine integers - the route validates the result
    with is_valid, so this only has to refuse to build a wrong shape."""
    parts = [p for p in code.replace(" ", "").split(",") if p != ""]
    if len(parts) != 9:
        raise ValueError(f"orientation code needs nine ints, got {len(parts)}")
    return np.array([int(p) for p in parts], dtype=int).reshape(3, 3)


def code_or_identity(code: str | None) -> np.ndarray:
    """None or "" is identity; anything else is parsed. Used wherever a
    stored orientation (which is NULL for identity) is turned into a
    matrix to apply."""
    if not code:
        return IDENTITY.copy()
    return from_code(code)


def is_valid(matrix: np.ndarray) -> bool:
    """True for one of the 24 proper axis-aligned rotations: every entry
    in {-1, 0, 1}, exactly one non-zero per row and per column, and
    determinant +1 (a rotation, not a reflection). The route runs this on
    every posted code, so garbage and mirror matrices are refused."""
    m = np.asarray(matrix)
    if m.shape != (3, 3):
        return False
    if not np.all(np.isin(m, (-1, 0, 1))):
        return False
    ones_per_row = np.sum(m != 0, axis=1)
    ones_per_col = np.sum(m != 0, axis=0)
    if not (np.all(ones_per_row == 1) and np.all(ones_per_col == 1)):
        return False
    return round(float(np.linalg.det(m))) == 1


def _derive_orientations() -> list[np.ndarray]:
    """The 24, derived by closing the three generators under
    multiplication rather than hand-listed - a hand-list is a table to
    keep correct, which is the whole thing this representation avoids."""
    seen: dict[str, np.ndarray] = {to_code(IDENTITY): IDENTITY.copy()}
    frontier = [IDENTITY.copy()]
    while frontier:
        current = frontier.pop()
        for turn in TURNS.values():
            nxt = turn @ current
            key = to_code(nxt)
            if key not in seen:
                seen[key] = nxt
                frontier.append(nxt)
    return list(seen.values())


#: All 24 valid orientations, as int matrices.
ORIENTATIONS = _derive_orientations()
#: Their canonical codes, for the tests and for anything that wants to
#: enumerate the set.
ORIENTATION_CODES = frozenset(to_code(m) for m in ORIENTATIONS)


def apply(vectors: np.ndarray, code: str | None) -> np.ndarray:
    """Rotate an (N, 3, 3) triangle array by a stored orientation.

    v' = M v for each vertex, which for numpy's row vectors is `v @ M.T`.
    The matrix entries are 0/+-1 so the rotation is exact; M.T is cast to
    the vertices' own dtype to keep a float32 mesh float32."""
    matrix = code_or_identity(code)
    array = np.asarray(vectors)
    if is_identity(matrix):
        return array
    flat = array.reshape(-1, 3)
    turned = flat @ matrix.T.astype(array.dtype)
    return turned.reshape(array.shape)


def turn(code: str | None, axis: str) -> str | None:
    """The code after one +90 degree turn about a world axis, or None if
    that lands back on identity (so the caller stores NULL). Pre-multiply:
    M <- R_axis . M."""
    if axis not in TURNS:
        raise ValueError(f"axis must be one of {sorted(TURNS)}, got {axis!r}")
    result = TURNS[axis] @ code_or_identity(code)
    return None if is_identity(result) else to_code(result)


def is_identity(matrix: np.ndarray) -> bool:
    return bool(np.array_equal(np.asarray(matrix), IDENTITY))


def canonical_or_none(code: str | None) -> str | None:
    """The code an admin's POST should be STORED as: None for identity or
    empty, the canonical nine-int code otherwise. Assumes the matrix has
    already passed is_valid."""
    if not code:
        return None
    matrix = from_code(code)
    return None if is_identity(matrix) else to_code(matrix)
