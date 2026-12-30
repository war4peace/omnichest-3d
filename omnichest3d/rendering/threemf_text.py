"""The points and triangles of a `.3mf`, read from its text by a small C
library, native/threemf_scan.c.

WHY. A `.3mf` keeps its mesh as XML, one element for each point and triangle,
and an XML parser makes a Python object of each: 45 to 50 seconds for a file
of 15 million triangles, nearly all of the time its 3D view took to open. The
library reads the same numbers from the same text in 1.5 seconds, and holds
nothing but the numbers.

WHAT IT LEAVES. Everything but the insides of `<vertices>` and `<triangles>`
comes back as the skeleton, a small XML text, for threemf_mesh.py to read as
it always has. So nothing about objects, parts, transforms or the build is
decided twice.

WHAT IT REFUSES. It knows the plain text the slicers and exporters write, and
answers UnknownText for anything else: a comment between two points, a number
Python would read and C would not, a DOCTYPE, UTF-16. threemf_mesh.py then
reads the part again with the XML parser alone, which also says what is wrong
with a damaged one.

The library is loaded on first use in each process, so the server's own
process never loads it. Without it (scripts/build-readers.sh builds it) every
`.3mf` is read by the XML parser, and the log says so once.
"""

from __future__ import annotations

import ctypes
import functools
import logging
import weakref
from dataclasses import dataclass

import numpy as np

from omnichest3d import config as config_module

log = logging.getLogger(__name__)

VERTICES = 1
TRIANGLES = 2

_OK = 0
_NO_MEMORY = 2


class UnknownText(ValueError):
    """The text holds something the library does not know."""


class _Taken(ctypes.Structure):
    """threemf_scan.c's `taken`, field for field."""

    _fields_ = [
        ("kind", ctypes.c_int64),
        ("count", ctypes.c_int64),
        ("painted_count", ctypes.c_int64),
        ("numbers", ctypes.c_void_p),
        ("painted", ctypes.c_void_p),
        ("codes", ctypes.c_void_p),
    ]


@dataclass(frozen=True)
class Run:
    """What one `<vertices>` or `<triangles>` held: (N, 3) numbers, 64-bit
    floats or integers. Of triangles, `painted` are those that carry a paint
    code and `codes` the number of each one's code in Scanner.codes()."""

    kind: int
    numbers: np.ndarray
    painted: np.ndarray
    codes: np.ndarray


@functools.cache
def library() -> ctypes.CDLL | None:
    """The built library, or None - said once a process - when it is not."""
    try:
        found = ctypes.CDLL(str(config_module.THREEMF_LIBRARY))
    except OSError as e:
        log.warning(
            "Large .3mf files are read slowly: the fast reader is not built (%s). scripts/build-readers.sh builds it.",
            e,
        )
        return None
    size, pointer = ctypes.c_size_t, ctypes.c_void_p
    for name, result, arguments in (
        ("new", pointer, []),
        ("feed", ctypes.c_int, [pointer, ctypes.c_char_p, size, ctypes.c_int]),
        ("skeleton", pointer, [pointer, ctypes.POINTER(size)]),
        ("take", ctypes.c_int, [pointer, size, ctypes.POINTER(_Taken)]),
        ("codes", size, [pointer, ctypes.POINTER(pointer), ctypes.POINTER(pointer)]),
        ("release", None, [pointer]),
        ("free", None, [pointer]),
    ):
        function = getattr(found, f"omnichest_3mf_{name}")
        function.restype, function.argtypes = result, arguments
    return found


class Scanner:
    """One part's text, fed in pieces of any length. For one thread at a
    time; two scanners never meet."""

    def __init__(self, reader: ctypes.CDLL) -> None:
        self._reader = reader
        self._scan = reader.omnichest_3mf_new()
        if not self._scan:
            raise MemoryError("no memory to read the 3MF")

    def __enter__(self) -> Scanner:
        return self

    def __exit__(self, *_exc) -> None:
        self._reader.omnichest_3mf_free(self._scan)
        self._scan = None

    def feed(self, data: bytes, *, last: bool = False) -> bytes:
        """Reads the next piece and returns the skeleton's. Raises
        UnknownText."""
        status = self._reader.omnichest_3mf_feed(self._scan, data, len(data), last)
        if status == _NO_MEMORY:
            raise MemoryError("no memory to read the 3MF")
        if status != _OK:
            raise UnknownText("not the plain text of a 3MF's mesh")
        size = ctypes.c_size_t()
        text = self._reader.omnichest_3mf_skeleton(self._scan, ctypes.byref(size))
        return ctypes.string_at(text, size.value) if size.value else b""

    def run(self, number: int, kind: int) -> Run:
        """The run `number`, counted from 0 in the order of the text. It must
        be read to its end, be of `kind`, and is given once."""
        taken = _Taken()
        if self._reader.omnichest_3mf_take(self._scan, number, ctypes.byref(taken)) != _OK or taken.kind != kind:
            raise UnknownText("the 3MF's mesh and its skeleton do not agree")
        width = ctypes.c_double if kind == VERTICES else ctypes.c_int64
        return Run(
            kind,
            self._own(taken.numbers, width, taken.count * 3).reshape(-1, 3),
            self._own(taken.painted, ctypes.c_int64, taken.painted_count),
            self._own(taken.codes, ctypes.c_int64, taken.painted_count),
        )

    def _own(self, address: int | None, kind, count: int) -> np.ndarray:
        """The library's memory as an array, freed with the last use of it:
        copying it would hold every mesh twice."""
        if not address:
            return np.empty(0, dtype=kind)
        memory = (kind * count).from_address(address)
        weakref.finalize(memory, self._reader.omnichest_3mf_release, address)
        return np.frombuffer(memory, dtype=kind)

    def codes(self) -> list[str]:
        """Every paint code met so far, each once, by its number."""
        text, ends = ctypes.c_void_p(), ctypes.c_void_p()
        count = self._reader.omnichest_3mf_codes(self._scan, ctypes.byref(text), ctypes.byref(ends))
        if not count:
            return []
        stops = (ctypes.c_uint64 * count).from_address(ends.value)
        whole = ctypes.string_at(text.value, stops[count - 1]).decode("ascii")
        starts = [0, *stops[: count - 1]]
        return [whole[start:stop] for start, stop in zip(starts, stops, strict=True)]
