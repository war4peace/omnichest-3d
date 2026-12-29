"""What a download holds (planning/unit_contents.py): the incoming half
of comparing by content.

Every download here is built on disk and classified by the real scanner,
so each test gets the unit production would. Checksums are computed in
the test from the bytes it wrote.
"""

import hashlib
import logging
import os
import zipfile
import zlib
from pathlib import Path

import pytest

from omnichest3d import library_db
from omnichest3d.discovery.models import IntakeKind
from omnichest3d.discovery.scanner import scan_stl_dl
from omnichest3d.planning import unit_contents as unit_contents_mod
from omnichest3d.planning.unit_contents import unit_contents


@pytest.fixture
def stl_dl(tmp_path) -> Path:
    path = tmp_path / "stl_dl"
    path.mkdir()
    return path


@pytest.fixture
def conn(tmp_path):
    config_path = tmp_path / "config"
    config_path.mkdir()
    connection = library_db.connect(config_path)
    library_db.initialize_schema(connection)
    yield connection
    connection.close()


def _zip(path: Path, entries: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


def _only_unit(stl_dl: Path):
    (unit,) = [u for u in scan_stl_dl(stl_dl) if u.kind is not IntakeKind.ORPHAN]
    return unit


def _by_path(contents):
    return {e.relative_path: e for e in contents.entries}


def _touch_later(path: Path, data: bytes) -> None:
    before = path.stat().st_mtime_ns
    path.write_bytes(data)
    os.utime(path, ns=(before + 10**9, before + 10**9))


# --- what a download holds ---


def test_an_archive_is_read_from_its_header_with_each_files_crc32(stl_dl):
    files = {"Dragon/body.stl": b"solid body" * 40, "Dragon/readme.txt": b"0.1 mm"}
    _zip(stl_dl / "Dragon.zip", {**files, "__MACOSX/Dragon/._body.stl": b"\x00\x05\x16\x07"})

    contents = unit_contents(_only_unit(stl_dl))

    entries = _by_path(contents)
    assert set(entries) == set(files)  # macOS metadata is dropped, as extraction drops it
    for path, data in files.items():
        assert entries[path].crc32 == zlib.crc32(data)
        assert entries[path].size_bytes == len(data)
        assert entries[path].sha256 is None  # a header has no SHA-256


def test_loose_files_are_read_for_both_checksums(stl_dl):
    (stl_dl / "Dragon.stl").write_bytes(b"solid dragon")
    (stl_dl / "Dragon.3mf").write_bytes(b"PK\x03\x04 dragon project")

    unit = _only_unit(stl_dl)
    assert unit.kind is IntakeKind.LOOSE_FILE_GROUP
    entries = _by_path(unit_contents(unit))

    assert entries["Dragon.stl"].sha256 == hashlib.sha256(b"solid dragon").digest()
    assert entries["Dragon.3mf"].crc32 == zlib.crc32(b"PK\x03\x04 dragon project")


def test_a_folder_is_read_without_its_macos_metadata_or_symlinks(stl_dl, tmp_path):
    folder = stl_dl / "Dragon"
    (folder / "parts").mkdir(parents=True)
    (folder / "parts" / "wing.stl").write_bytes(b"solid wing")
    (folder / ".DS_Store").write_bytes(b"finder")
    (folder / "__MACOSX").mkdir()
    (folder / "__MACOSX" / "._wing.stl").write_bytes(b"fork")
    outside = tmp_path / "outside.stl"
    outside.write_bytes(b"not in the download")
    (folder / "link.stl").symlink_to(outside)

    unit = _only_unit(stl_dl)
    assert unit.kind is IntakeKind.LOOSE_DIRECTORY
    entries = _by_path(unit_contents(unit))

    assert set(entries) == {"parts/wing.stl"}
    assert entries["parts/wing.stl"].sha256 == hashlib.sha256(b"solid wing").digest()


def test_a_picture_beside_an_archive_is_read_as_a_sidecar(stl_dl):
    _zip(stl_dl / "Dragon.zip", {"body.stl": b"solid"})
    (stl_dl / "Dragon.jpg").write_bytes(b"\xff\xd8\xff\xe0 cover")

    contents = unit_contents(_only_unit(stl_dl))

    assert [e.relative_path for e in contents.entries] == ["body.stl"]
    (sidecar,) = contents.sidecars
    assert sidecar.relative_path == "Dragon.jpg"
    assert sidecar.sha256 == hashlib.sha256(b"\xff\xd8\xff\xe0 cover").digest()


def test_an_archive_that_cannot_be_listed_is_unknown_and_not_cached(stl_dl, conn, monkeypatch):
    _zip(stl_dl / "Dragon.zip", {"body.stl": b"solid"})
    unit = _only_unit(stl_dl)
    monkeypatch.setattr(unit_contents_mod, "archive_listing", lambda u: (None, None, ""))

    assert unit_contents(unit, conn) is None
    assert library_db.get_source_contents(conn, unit.unit_id) is None


# --- cached, and never on a folder's own timestamp ---


def test_an_unchanged_archive_is_not_listed_twice(stl_dl, conn, monkeypatch):
    _zip(stl_dl / "Dragon.zip", {"body.stl": b"solid"})
    unit = _only_unit(stl_dl)
    first = unit_contents(unit, conn)
    listed = []
    real = unit_contents_mod.archive_listing

    def counting(u):
        listed.append(u)
        return real(u)

    monkeypatch.setattr(unit_contents_mod, "archive_listing", counting)
    writes = []
    monkeypatch.setattr(library_db, "put_source_contents", lambda *args: writes.append(args))

    assert unit_contents(unit, conn) == first
    assert listed == [] and writes == []


def test_a_replaced_archive_is_listed_again(stl_dl, conn):
    _zip(stl_dl / "Dragon.zip", {"body.stl": b"solid"})
    unit_contents(_only_unit(stl_dl), conn)

    _zip(stl_dl / "Dragon.zip", {"body.stl": b"solid, but the vendor fixed it"})
    os.utime(stl_dl / "Dragon.zip", ns=(2 * 10**18, 2 * 10**18))
    again = unit_contents(_only_unit(stl_dl), conn)

    assert _by_path(again)["body.stl"].crc32 == zlib.crc32(b"solid, but the vendor fixed it")


def test_an_edited_file_inside_a_folder_is_read_again_though_the_folder_did_not_change(
    stl_dl, conn, monkeypatch
):
    """The reason the cache is not keyed on the folder: editing a file in
    place moves neither the folder's size nor its mtime."""
    folder = stl_dl / "Dragon"
    folder.mkdir()
    (folder / "a.stl").write_bytes(b"first version")
    (folder / "b.stl").write_bytes(b"untouched")
    unit_contents(_only_unit(stl_dl), conn)
    folder_before = folder.stat()

    _touch_later(folder / "a.stl", b"second version")
    assert (folder.stat().st_size, folder.stat().st_mtime_ns) == (
        folder_before.st_size,
        folder_before.st_mtime_ns,
    )
    reads = []
    real = unit_contents_mod.hash_file

    def counting(path):
        reads.append(path.name)
        return real(path)

    monkeypatch.setattr(unit_contents_mod, "hash_file", counting)
    entries = _by_path(unit_contents(_only_unit(stl_dl), conn))

    assert reads == ["a.stl"]
    assert entries["a.stl"].sha256 == hashlib.sha256(b"second version").digest()


# --- what can never count as found ---


def test_a_file_that_changes_while_it_is_read_has_no_checksum(stl_dl, monkeypatch):
    folder = stl_dl / "Dragon"
    folder.mkdir()
    (folder / "growing.stl").write_bytes(b"part one")
    real = unit_contents_mod.hash_file

    def still_arriving(path):
        answer = real(path)
        _touch_later(path, b"part one, part two")
        return answer

    monkeypatch.setattr(unit_contents_mod, "hash_file", still_arriving)
    (entry,) = unit_contents(_only_unit(stl_dl)).entries

    assert (entry.crc32, entry.sha256) == (None, None)


def test_a_file_that_cannot_be_read_is_kept_with_no_checksum_and_logged(stl_dl, monkeypatch, caplog):
    folder = stl_dl / "Dragon"
    folder.mkdir()
    (folder / "locked.stl").write_bytes(b"secret")

    def refusing(path):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(unit_contents_mod, "hash_file", refusing)
    with caplog.at_level(logging.WARNING, logger="omnichest3d.access"):
        (entry,) = unit_contents(_only_unit(stl_dl)).entries

    assert (entry.relative_path, entry.crc32, entry.sha256) == ("locked.stl", None, None)
    assert any("locked.stl" in r.getMessage() for r in caplog.records)
