from omnichest3d import library_db
from omnichest3d.discovery.models import IntakeKind, IntakeUnit, SourceFile
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.execution.signatures import hash_source
from omnichest3d.planning import library_match as library_match_mod
from omnichest3d.planning.library_match import check_already_in_library
from omnichest3d.execution.pack_scan import scan_pack
from pathlib import Path


def _archive_unit(path) -> IntakeUnit:
    return IntakeUnit(
        kind=IntakeKind.SINGLE_ARCHIVE,
        display_name=path.stem,
        sources=(SourceFile(name=path.name, path=path, size_bytes=path.stat().st_size, ext="zip"),),
    )


def _accept_at(conn, tmp_path, name, source_hash) -> None:
    dest = tmp_path / "stl_out" / name
    dest.mkdir(parents=True)
    (dest / "model.stl").write_bytes(b"x")
    record = UnitRecord(
        unit_id=f"unit-{name}",
        display_name=name,
        kind="single_archive",
        sources=[f"/stl_dl/{name}.zip"],
        destination_path=str(dest),
        outcome="extracted",
        source_hash=source_hash,
    )
    library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))


def test_matched_content_returns_pack_details(tmp_path):
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)

    archive = tmp_path / "stl_dl" / "pack.zip"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"identical bytes")
    unit = _archive_unit(archive)
    _accept_at(conn, tmp_path, "pack", source_hash=hash_source(unit))

    match = check_already_in_library(unit, conn)

    assert match.matched
    assert match.source_hash == hash_source(unit)
    assert match.pack_name == "pack"
    assert match.pack_accepted_at
    assert match.pack_stl_out_path == str(tmp_path / "stl_out" / "pack")


def test_unmatched_content_still_returns_computed_hash(tmp_path):
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)

    archive = tmp_path / "stl_dl" / "pack.zip"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"never seen before")
    unit = _archive_unit(archive)

    match = check_already_in_library(unit, conn)

    assert not match.matched
    assert match.source_hash == hash_source(unit)
    assert match.pack_name == ""


def test_matched_content_under_a_different_filename_still_matches(tmp_path):
    # The headline capability this module exists for: a re-download under
    # a totally different name still matches by content.
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)

    original = tmp_path / "stl_dl" / "original_name.zip"
    original.parent.mkdir(parents=True)
    original.write_bytes(b"same bytes either way")
    _accept_at(conn, tmp_path, "pack", source_hash=hash_source(_archive_unit(original)))

    renamed = tmp_path / "stl_dl" / "totally_different_name.zip"
    renamed.write_bytes(b"same bytes either way")
    match = check_already_in_library(_archive_unit(renamed), conn)

    assert match.matched
    assert match.pack_name == "pack"


# --- source_hash_cache: avoiding a redundant re-hash across two separate
# calls (the real scenario: Pre-check, then Run, moments later) ---


def test_second_call_for_an_unchanged_unit_does_not_rehash(tmp_path, monkeypatch):
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)

    archive = tmp_path / "stl_dl" / "pack.zip"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"some real content")

    first = check_already_in_library(_archive_unit(archive), conn)

    def _boom(*args, **kwargs):
        raise AssertionError("must not re-hash an unchanged, already-cached unit")

    monkeypatch.setattr(library_match_mod, "hash_source", _boom)

    # A brand-new IntakeUnit built fresh from the same path - simulating a
    # second, independent scan (e.g. Run's own internal re-verify pass)
    # rather than reusing the same Python object.
    second = check_already_in_library(_archive_unit(archive), conn)

    assert second.source_hash == first.source_hash


def test_first_call_populates_the_cache(tmp_path):
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)

    archive = tmp_path / "stl_dl" / "pack.zip"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"some real content")
    unit = _archive_unit(archive)

    match = check_already_in_library(unit, conn)

    fingerprint = library_match_mod.content_fingerprint(_archive_unit(archive))
    assert library_db.get_cached_source_hash(conn, unit.unit_id, fingerprint) == match.source_hash


def test_a_changed_file_is_rehashed_and_the_cache_is_updated(tmp_path):
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)

    archive = tmp_path / "stl_dl" / "pack.zip"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"original content")
    first = check_already_in_library(_archive_unit(archive), conn)

    archive.write_bytes(b"different content, different size!!")  # new size AND new mtime
    second = check_already_in_library(_archive_unit(archive), conn)

    assert second.source_hash != first.source_hash
    assert second.source_hash == hash_source(_archive_unit(archive))
