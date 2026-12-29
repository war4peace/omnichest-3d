from pathlib import Path

import pytest

from omnichest3d.discovery.models import SourceFile
from omnichest3d.execution.concat import concatenate_parts


def _write(path: Path, data: bytes) -> SourceFile:
    path.write_bytes(data)
    return SourceFile(name=path.name, path=path, size_bytes=len(data), ext=path.suffix.lstrip("."))


def test_byte_exact_reconstruction(tmp_path):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    part1 = _write(src_dir / "pack--001.zip", b"A" * 100)
    part2 = _write(src_dir / "pack--002.zip", b"B" * 50)

    scratch = tmp_path / "scratch"
    result = concatenate_parts((part1, part2), "pack.zip", scratch)

    assert result.read_bytes() == b"A" * 100 + b"B" * 50
    assert result.name == "pack.zip"


def test_order_follows_input_tuple_not_filename(tmp_path):
    # MultipartGroup.parts is always already sorted by part number before
    # reaching concatenate_parts — this test locks in that concatenate_parts
    # trusts that order rather than re-deriving it from filenames.
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    first = _write(src_dir / "z-part.bin", b"first")
    second = _write(src_dir / "a-part.bin", b"second")

    scratch = tmp_path / "scratch"
    result = concatenate_parts((first, second), "combined.bin", scratch)

    assert result.read_bytes() == b"firstsecond"


def test_size_mismatch_raises(tmp_path):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    part = _write(src_dir / "p.bin", b"real data")
    # Lie about the size to trigger the integrity check.
    lying_part = SourceFile(name=part.name, path=part.path, size_bytes=9999, ext="bin")

    scratch = tmp_path / "scratch"
    with pytest.raises(ValueError):
        concatenate_parts((lying_part,), "out.bin", scratch)
    assert not (scratch / "out.bin").exists()
