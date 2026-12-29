import zipfile

from omnichest3d.discovery.models import IntakeKind, IntakeUnit, SourceFile
from omnichest3d.planning.duplicate_verification import verify_duplicate_pair


def _make_zip(path, entries: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


def _dir_source(path) -> SourceFile:
    return SourceFile(name=path.name, path=path, size_bytes=0, ext="", is_dir=True)


def _archive_source(path) -> SourceFile:
    return SourceFile(name=path.name, path=path, size_bytes=path.stat().st_size, ext="zip")


def _pair_unit(dir_path, archive_path) -> IntakeUnit:
    return IntakeUnit(
        kind=IntakeKind.DUPLICATE_PAIR,
        display_name=dir_path.name,
        sources=(_dir_source(dir_path), _archive_source(archive_path)),
    )


def test_identical_content_is_safe(tmp_path):
    folder = tmp_path / "Pack"
    folder.mkdir()
    (folder / "model.stl").write_bytes(b"x" * 100)

    archive = tmp_path / "Pack.zip"
    _make_zip(archive, {"model.stl": b"x" * 100})

    unit = _pair_unit(folder, archive)
    safe_note, unsafe_note = verify_duplicate_pair(unit)

    assert safe_note is not None
    assert safe_note.startswith("The folder has every file of the archive")
    assert unsafe_note is None


def test_archive_subset_of_folder_is_safe(tmp_path):
    # Real case from stl_dl: folder has extra files the archive doesn't.
    folder = tmp_path / "Pack"
    folder.mkdir()
    (folder / "model.stl").write_bytes(b"x" * 100)
    (folder / "extra_variant.3mf").write_bytes(b"y" * 50)

    archive = tmp_path / "Pack.zip"
    _make_zip(archive, {"model.stl": b"x" * 100})

    unit = _pair_unit(folder, archive)
    safe_note, unsafe_note = verify_duplicate_pair(unit)

    assert safe_note is not None
    assert safe_note.startswith("The folder has every file of the archive")
    assert unsafe_note is None


def test_archive_has_content_not_in_folder_is_not_safe(tmp_path):
    folder = tmp_path / "Pack"
    folder.mkdir()
    (folder / "model.stl").write_bytes(b"x" * 100)

    archive = tmp_path / "Pack.zip"
    _make_zip(archive, {"model.stl": b"x" * 100, "extra_in_archive_only.stl": b"z" * 20})

    unit = _pair_unit(folder, archive)
    safe_note, unsafe_note = verify_duplicate_pair(unit)

    assert safe_note is None
    assert unsafe_note is not None
    assert unsafe_note == "The folder lacks 1 file of the archive."


def test_same_name_different_size_is_not_safe(tmp_path):
    folder = tmp_path / "Pack"
    folder.mkdir()
    (folder / "model.stl").write_bytes(b"x" * 100)

    archive = tmp_path / "Pack.zip"
    _make_zip(archive, {"model.stl": b"x" * 999})  # same name, different size

    unit = _pair_unit(folder, archive)
    safe_note, unsafe_note = verify_duplicate_pair(unit)

    assert safe_note is None
    assert unsafe_note is not None


def test_multipart_archive_side_is_out_of_scope(tmp_path):
    folder = tmp_path / "Pack"
    folder.mkdir()
    (folder / "model.stl").write_bytes(b"x" * 100)

    part1 = tmp_path / "Pack.part1.rar"
    part1.write_bytes(b"a")
    part2 = tmp_path / "Pack.part2.rar"
    part2.write_bytes(b"b")

    unit = IntakeUnit(
        kind=IntakeKind.DUPLICATE_PAIR,
        display_name="Pack",
        sources=(
            _dir_source(folder),
            SourceFile(name=part1.name, path=part1, size_bytes=1, ext="rar"),
            SourceFile(name=part2.name, path=part2, size_bytes=1, ext="rar"),
        ),
    )
    safe_note, unsafe_note = verify_duplicate_pair(unit)

    assert safe_note is None
    assert unsafe_note is None


def test_lone_multipart_convention_file_is_out_of_scope(tmp_path):
    # A single "part1.rar"-named file matches a multipart convention even
    # on its own - stay cautious, don't attempt verification.
    folder = tmp_path / "Pack"
    folder.mkdir()
    (folder / "model.stl").write_bytes(b"x" * 100)

    part1 = tmp_path / "Pack.part1.rar"
    part1.write_bytes(b"a")

    unit = IntakeUnit(
        kind=IntakeKind.DUPLICATE_PAIR,
        display_name="Pack",
        sources=(_dir_source(folder), SourceFile(name=part1.name, path=part1, size_bytes=1, ext="rar")),
    )
    safe_note, unsafe_note = verify_duplicate_pair(unit)

    assert safe_note is None
    assert unsafe_note is None


def test_unreadable_archive_is_not_verified(tmp_path):
    folder = tmp_path / "Pack"
    folder.mkdir()
    (folder / "model.stl").write_bytes(b"x" * 100)

    archive = tmp_path / "Pack.zip"
    archive.write_bytes(b"not actually a zip file")

    unit = _pair_unit(folder, archive)
    safe_note, unsafe_note = verify_duplicate_pair(unit)

    assert safe_note is None
    assert unsafe_note is None
