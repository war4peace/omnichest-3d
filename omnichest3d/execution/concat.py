"""Reassembles a DASH_DASH_NNN raw byte-split archive.

Empirically confirmed (via `unzip -l` on a real Derek Dalen--001.zip
part alone, which parses a truncated local file header with no central
directory) that this convention is a naive byte-split, not an
archive-native multi-volume format. Fix: concatenate the parts back into
a single scratch file, then dispatch normally by the real extension.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from omnichest3d.discovery.models import SourceFile

_CHUNK_SIZE = 8 * 1024 * 1024


def concatenate_parts(parts: tuple[SourceFile, ...], base_name: str, scratch_dir: Path) -> Path:
    """parts must already be sorted in ascending part-number order (as
    MultipartGroup.parts is). base_name is expected to already include
    the real extension (as RE_DASHDASH captures it, e.g. 'Derek
    Dalen.zip').
    """
    scratch_dir.mkdir(parents=True, exist_ok=True)
    output_path = scratch_dir / base_name

    total_expected = sum(p.size_bytes for p in parts)
    with open(output_path, "wb") as out:
        for part in parts:
            with open(part.path, "rb") as f:
                shutil.copyfileobj(f, out, length=_CHUNK_SIZE)

    actual = output_path.stat().st_size
    if actual != total_expected:
        output_path.unlink(missing_ok=True)
        raise ValueError(f"concatenated size {actual} != expected {total_expected} for {base_name!r}")

    return output_path
