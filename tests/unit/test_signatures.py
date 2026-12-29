import hashlib

from omnichest3d.discovery.models import IntakeKind, IntakeUnit, SourceFile
from omnichest3d.execution.signatures import hash_source, manifest_hash


def _archive_source(path) -> SourceFile:
    return SourceFile(name=path.name, path=path, size_bytes=path.stat().st_size, ext=path.suffix.lstrip("."))


def _dir_source(path) -> SourceFile:
    return SourceFile(name=path.name, path=path, size_bytes=0, ext="", is_dir=True)


def test_hash_source_single_archive_matches_manual_sha256(tmp_path):
    archive = tmp_path / "pack.zip"
    archive.write_bytes(b"some archive bytes")
    unit = IntakeUnit(kind=IntakeKind.SINGLE_ARCHIVE, display_name="pack", sources=(_archive_source(archive),))

    assert hash_source(unit) == hashlib.sha256(b"some archive bytes").hexdigest()


def test_hash_source_multipart_group_is_order_sensitive(tmp_path):
    part1 = tmp_path / "pack.part1.rar"
    part1.write_bytes(b"AAAA")
    part2 = tmp_path / "pack.part2.rar"
    part2.write_bytes(b"BBBB")

    forward = IntakeUnit(
        kind=IntakeKind.MULTIPART_ARCHIVE_GROUP,
        display_name="pack",
        sources=(_archive_source(part1), _archive_source(part2)),
    )
    reversed_order = IntakeUnit(
        kind=IntakeKind.MULTIPART_ARCHIVE_GROUP,
        display_name="pack",
        sources=(_archive_source(part2), _archive_source(part1)),
    )

    assert hash_source(forward) == hashlib.sha256(b"AAAABBBB").hexdigest()
    assert hash_source(forward) != hash_source(reversed_order)


def test_hash_source_loose_directory_uses_manifest_hash(tmp_path):
    folder = tmp_path / "pack"
    folder.mkdir()
    (folder / "model.stl").write_bytes(b"x" * 10)
    unit = IntakeUnit(kind=IntakeKind.LOOSE_DIRECTORY, display_name="pack", sources=(_dir_source(folder),))

    assert hash_source(unit) == manifest_hash(folder)


def test_hash_source_duplicate_pair_uses_manifest_hash_of_directory_side(tmp_path):
    folder = tmp_path / "pack"
    folder.mkdir()
    (folder / "model.stl").write_bytes(b"x" * 10)
    archive = tmp_path / "pack.zip"
    archive.write_bytes(b"irrelevant for this signature")
    unit = IntakeUnit(
        kind=IntakeKind.DUPLICATE_PAIR,
        display_name="pack",
        sources=(_dir_source(folder), _archive_source(archive)),  # dir always first, per scanner.py convention
    )

    assert hash_source(unit) == manifest_hash(folder)


def test_manifest_hash_insensitive_to_content_change_preserving_path_and_size(tmp_path):
    folder = tmp_path / "pack"
    folder.mkdir()
    (folder / "model.stl").write_bytes(b"x" * 10)
    before = manifest_hash(folder)

    (folder / "model.stl").write_bytes(b"y" * 10)  # same path, same size, different bytes

    assert manifest_hash(folder) == before


def test_manifest_hash_sensitive_to_rename_or_resize(tmp_path):
    folder = tmp_path / "pack"
    folder.mkdir()
    (folder / "model.stl").write_bytes(b"x" * 10)
    baseline = manifest_hash(folder)

    renamed = tmp_path / "pack2"
    renamed.mkdir()
    (renamed / "renamed.stl").write_bytes(b"x" * 10)
    assert manifest_hash(renamed) != baseline

    resized = tmp_path / "pack3"
    resized.mkdir()
    (resized / "model.stl").write_bytes(b"x" * 11)
    assert manifest_hash(resized) != baseline


def test_manifest_hash_deterministic_regardless_of_construction_order(tmp_path):
    a = tmp_path / "a"
    (a / "sub").mkdir(parents=True)
    (a / "one.stl").write_bytes(b"1")
    (a / "sub" / "two.stl").write_bytes(b"22")

    b = tmp_path / "b"
    (b / "sub").mkdir(parents=True)
    (b / "sub" / "two.stl").write_bytes(b"22")  # written in the opposite order
    (b / "one.stl").write_bytes(b"1")

    assert manifest_hash(a) == manifest_hash(b)


def test_hash_source_loose_file_group_hashes_name_size_pairs_without_reading_content(tmp_path, monkeypatch):
    a = tmp_path / "model.stl"
    a.write_bytes(b"x" * 10)
    unit = IntakeUnit(
        kind=IntakeKind.LOOSE_FILE_GROUP,
        display_name="model",
        sources=(SourceFile(name=a.name, path=a, size_bytes=a.stat().st_size, ext="stl"),),
    )

    def _boom(*args, **kwargs):
        raise AssertionError("LOOSE_FILE_GROUP must not open file contents")

    monkeypatch.setattr("builtins.open", _boom)

    assert hash_source(unit)  # must not raise, must return something


def test_hash_source_manifest_kinds_never_read_file_contents(tmp_path, monkeypatch):
    folder = tmp_path / "pack"
    folder.mkdir()
    (folder / "model.stl").write_bytes(b"x" * 10)
    unit = IntakeUnit(kind=IntakeKind.LOOSE_DIRECTORY, display_name="pack", sources=(_dir_source(folder),))

    def _boom(*a, **k):
        raise AssertionError("manifest-hash kinds must not open file contents")

    monkeypatch.setattr("builtins.open", _boom)

    hash_source(unit)  # must not raise


def test_manifest_hash_from_entries_matches_a_real_directory_walk(tmp_path):
    """execution/reconcile.py computes the hash from its own single walk
    rather than calling manifest_hash - the two must not be allowed to
    drift, or a reconciled pack's stored hash would never compare equal
    to a run-recorded one."""
    from omnichest3d.execution.signatures import manifest_hash_from_entries

    root = tmp_path / "pack"
    (root / "deep").mkdir(parents=True)
    (root / "a.stl").write_bytes(b"aaa")
    (root / "deep" / "b.stl").write_bytes(b"bb")
    (root / "deep" / "c.txt").write_bytes(b"c")

    entries = [(p.relative_to(root).as_posix(), p.stat().st_size) for p in root.rglob("*") if p.is_file()]

    assert manifest_hash_from_entries(entries) == manifest_hash(root)
    # Order must not matter - the shared _hash_entries sorts.
    assert manifest_hash_from_entries(reversed(entries)) == manifest_hash(root)
