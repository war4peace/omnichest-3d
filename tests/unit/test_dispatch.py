import os
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

from omnichest3d import copying
from omnichest3d.constants import EXTRACTION_TIMEOUT_SECONDS
from omnichest3d.discovery.models import ArchiveConvention, IntakeKind, IntakeUnit, MultipartGroup, SourceFile
from omnichest3d.execution import dispatch as dispatch_mod
from omnichest3d.execution.dispatch import drop_symlinks, extract_unit, make_tree_writable


def _sf(path: Path) -> SourceFile:
    return SourceFile(name=path.name, path=path, size_bytes=path.stat().st_size, ext=path.suffix.lstrip(".").lower())


def _make_zip(path: Path, entries: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


def test_single_zip_archive_extracts(tmp_path):
    archive = tmp_path / "couch_clamp.zip"
    _make_zip(archive, {"model.stl": b"solid fake"})

    dest = tmp_path / "dest"
    dest.mkdir()
    scratch = tmp_path / "scratch"

    unit = IntakeUnit(kind=IntakeKind.SINGLE_ARCHIVE, display_name="couch_clamp", sources=(_sf(archive),))
    result = extract_unit(unit, dest, scratch)

    assert result.success
    assert (dest / "model.stl").read_bytes() == b"solid fake"
    assert [op.op for op in result.operations] == ["extract"]


def test_single_archive_failure_routes_to_error_detail(tmp_path):
    bad_archive = tmp_path / "corrupt.zip"
    bad_archive.write_bytes(b"not actually a zip file")

    dest = tmp_path / "dest"
    dest.mkdir()
    scratch = tmp_path / "scratch"

    unit = IntakeUnit(kind=IntakeKind.SINGLE_ARCHIVE, display_name="corrupt", sources=(_sf(bad_archive),))
    result = extract_unit(unit, dest, scratch)

    assert not result.success
    assert "extraction failed" in result.error_detail


def test_make_tree_writable_adds_owner_write_bit(tmp_path):
    # Real bug found running against real downloads: a "Color" folder
    # extracted from a real archive at 0o555 (read+execute only, no
    # write for anyone, not even its own owner) - shutil.rmtree can't
    # unlink files out of a write-less directory, which made
    # compaction's move of it raise a real PermissionError over NFS
    # (root_squash means root doesn't get the usual local bypass) and
    # fail the whole unit. Asserts the chmod effect directly rather than
    # the resulting deletability, since root running this test suite
    # locally bypasses DAC permission checks entirely (confirmed real:
    # shutil.rmtree on a 0o555 dir succeeds here) - that bypass is
    # exactly what doesn't happen over the real NFS mount.
    tree = tmp_path / "extracted"
    readonly_dir = tree / "Color"
    readonly_dir.mkdir(parents=True)
    readonly_file = readonly_dir / "1.jpg"
    readonly_file.write_bytes(b"fake jpg")
    readonly_dir.chmod(0o555)
    readonly_file.chmod(0o444)

    make_tree_writable(tree)

    assert readonly_dir.stat().st_mode & 0o700 == 0o700
    assert readonly_file.stat().st_mode & 0o600 == 0o600


def test_drop_symlinks_removes_every_link_and_nothing_else(tmp_path):
    """Every link goes - escaping or not, to a file or a folder, dangling or
    not - and what they pointed at is untouched."""
    outside = tmp_path / "outside"
    (outside / "sub").mkdir(parents=True)
    (outside / "secret.db").write_bytes(b"secret")
    (outside / "sub" / "deep.txt").write_bytes(b"deep")
    tree = tmp_path / "extracted"
    (tree / "Parts" / "_img_").mkdir(parents=True)
    (tree / "Parts" / "model.stl").write_bytes(b"model")
    (tree / "Parts" / "_img_" / "model.jpg").write_bytes(b"author's picture")
    (tree / "Parts" / "leak.stl").symlink_to(outside / "secret.db")
    (tree / "Parts" / "_img_" / "other.jpg").symlink_to(outside / "secret.db")
    (tree / "folder_link").symlink_to(outside)
    (tree / "inside.stl").symlink_to(tree / "Parts" / "model.stl")
    (tree / "dangling.stl").symlink_to("nowhere.stl")

    removed = drop_symlinks(tree)

    assert removed == 5
    assert sorted(str(p.relative_to(tree)) for p in tree.rglob("*")) == [
        "Parts",
        "Parts/_img_",
        "Parts/_img_/model.jpg",
        "Parts/model.stl",
    ]
    assert (outside / "secret.db").read_bytes() == b"secret"
    assert (outside / "sub" / "deep.txt").read_bytes() == b"deep"


def test_drop_symlinks_on_a_tree_without_links_is_a_noop(tmp_path):
    tree = tmp_path / "extracted"
    (tree / "a").mkdir(parents=True)
    (tree / "a" / "model.stl").write_bytes(b"model")

    assert drop_symlinks(tree) == 0
    assert (tree / "a" / "model.stl").read_bytes() == b"model"


def test_a_loose_folders_links_arrive_as_links_not_as_their_targets(tmp_path):
    """LOOSE_DIRECTORY goes through copy_tree, which used to follow each
    link; now the link is copied as a link, for drop_symlinks to remove."""
    outside = tmp_path / "outside.db"
    outside.write_bytes(b"secret")
    folder = tmp_path / "stl_dl" / "Loose Pack"
    folder.mkdir(parents=True)
    (folder / "model.stl").write_bytes(b"model")
    (folder / "leak.stl").symlink_to(outside)
    source = SourceFile(name=folder.name, path=folder, size_bytes=0, ext="", is_dir=True)
    unit = IntakeUnit(kind=IntakeKind.LOOSE_DIRECTORY, display_name="Loose Pack", sources=(source,))
    dest = tmp_path / "dest"
    dest.mkdir()

    result = extract_unit(unit, dest, tmp_path / "scratch")

    assert result.success
    assert (dest / "Loose Pack" / "leak.stl").is_symlink()
    assert drop_symlinks(dest) == 1
    assert sorted(p.name for p in (dest / "Loose Pack").iterdir()) == ["model.stl"]


def test_seven_z_native_multipart_extracts(tmp_path):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    payload = src_dir / "model.stl"
    payload_bytes = os.urandom(5000)  # incompressible, so -v1k actually forces multiple volumes
    payload.write_bytes(payload_bytes)

    seven_z_base = src_dir / "BigPack.7z"
    subprocess.run(
        ["7z", "a", "-mx=0", "-v1k", str(seven_z_base), str(payload)],
        check=True,
        capture_output=True,
    )
    volumes = sorted(src_dir.glob("BigPack.7z.0*"))
    assert len(volumes) >= 2, "expected 7z to actually split into multiple volumes"

    parts = tuple(_sf(v) for v in volumes)
    group = MultipartGroup(
        convention=ArchiveConvention.SEVEN_Z_NATIVE,
        base_name="BigPack",
        parts=parts,
        part_numbers=tuple(range(1, len(parts) + 1)),
        is_complete=True,
        missing_numbers=(),
    )
    unit = IntakeUnit(kind=IntakeKind.MULTIPART_ARCHIVE_GROUP, display_name="BigPack", sources=parts, multipart=group)

    dest = tmp_path / "dest"
    dest.mkdir()
    scratch = tmp_path / "scratch"
    result = extract_unit(unit, dest, scratch)

    assert result.success
    assert (dest / "model.stl").read_bytes() == payload_bytes


def test_dashdash_nnn_synthetic_round_trip(tmp_path):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    real_zip = src_dir / "_reference.zip"
    _make_zip(real_zip, {"model.stl": b"real content here"})
    raw = real_zip.read_bytes()
    midpoint = len(raw) // 2

    part1_path = src_dir / "Pack--001.zip"
    part2_path = src_dir / "Pack--002.zip"
    part1_path.write_bytes(raw[:midpoint])
    part2_path.write_bytes(raw[midpoint:])

    parts = (_sf(part1_path), _sf(part2_path))
    group = MultipartGroup(
        convention=ArchiveConvention.DASH_DASH_NNN,
        base_name="Pack.zip",
        parts=parts,
        part_numbers=(1, 2),
        is_complete=True,
        missing_numbers=(),
    )
    unit = IntakeUnit(kind=IntakeKind.MULTIPART_ARCHIVE_GROUP, display_name="Pack", sources=parts, multipart=group)

    dest = tmp_path / "dest"
    dest.mkdir()
    scratch = tmp_path / "scratch"
    result = extract_unit(unit, dest, scratch)

    assert result.success
    assert (dest / "model.stl").read_bytes() == b"real content here"
    ops = [op.op for op in result.operations]
    assert ops == ["concat", "extract", "cleanup"]
    # Scratch file must not survive past extraction.
    assert not any(scratch.iterdir()) if scratch.exists() else True


def test_dashdash_nnn_warning_on_reassembly_is_a_failure_not_silent_success(tmp_path):
    # Real bug: if two independently-complete archives happen to match
    # the --NNN naming pattern (discovery/volume_sets.py is the
    # primary defense, but this is
    # the defense-in-depth backstop here in execution), concatenating
    # them and extracting produces a real warning ("extra bytes ...")
    # while silently discarding everything before the last part's own
    # valid central directory. Unlike a real archive's own warnings
    # (exit 1 = success elsewhere in this file), DASH_DASH_NNN requires
    # a clean exit 0 - any warning on a reassembly the app just built
    # itself must route to failure, never a silent accept.
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    part1_path = src_dir / "Pack--001.zip"
    part2_path = src_dir / "Pack--002.zip"
    _make_zip(part1_path, {"model_a.stl": b"a" * 100})
    _make_zip(part2_path, {"model_b.stl": b"b" * 100})

    parts = (_sf(part1_path), _sf(part2_path))
    group = MultipartGroup(
        convention=ArchiveConvention.DASH_DASH_NNN,
        base_name="Pack.zip",
        parts=parts,
        part_numbers=(1, 2),
        is_complete=True,
        missing_numbers=(),
    )
    unit = IntakeUnit(kind=IntakeKind.MULTIPART_ARCHIVE_GROUP, display_name="Pack", sources=parts, multipart=group)

    dest = tmp_path / "dest"
    dest.mkdir()
    result = extract_unit(unit, dest, tmp_path / "scratch")

    assert not result.success
    assert "not clean" in result.error_detail


def test_loose_file_group_copies_without_archive_tool(tmp_path):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    model = src_dir / "this_model.3mf"
    sidecar = src_dir / "this_model.png"
    model.write_bytes(b"3mf-bytes")
    sidecar.write_bytes(b"png-bytes")

    dest = tmp_path / "dest"
    dest.mkdir()
    scratch = tmp_path / "scratch"

    unit = IntakeUnit(
        kind=IntakeKind.LOOSE_FILE_GROUP,
        display_name="this_model",
        sources=(_sf(model), _sf(sidecar)),
    )
    result = extract_unit(unit, dest, scratch)

    assert result.success
    assert (dest / "this_model.3mf").read_bytes() == b"3mf-bytes"
    assert (dest / "this_model.png").read_bytes() == b"png-bytes"


def test_duplicate_pair_copies_folder_only_not_the_archive(tmp_path):
    # Only reachable when dry-run's verify_duplicate_pair already
    # confirmed the archive is redundant - the folder is the real
    # content, the archive source must NOT be copied alongside it.
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    folder = src_dir / "Stillwood Forest Rose"
    folder.mkdir()
    (folder / "model.stl").write_bytes(b"folder-content")
    archive = src_dir / "Stillwood Forest Rose.zip"
    archive.write_bytes(b"zip-bytes-never-copied")

    dir_source = SourceFile(name=folder.name, path=folder, size_bytes=0, ext="", is_dir=True)
    archive_source = _sf(archive)
    unit = IntakeUnit(
        kind=IntakeKind.DUPLICATE_PAIR,
        display_name="Stillwood Forest Rose",
        sources=(dir_source, archive_source),
    )

    dest = tmp_path / "dest"
    dest.mkdir()
    result = extract_unit(unit, dest, tmp_path / "scratch")

    assert result.success
    assert (dest / "Stillwood Forest Rose" / "model.stl").read_bytes() == b"folder-content"
    assert not (dest / "Stillwood Forest Rose.zip").exists()
    assert [op.op for op in result.operations] == ["copy"]
    assert result.operations[0].source == folder


def test_warning_exit_code_still_counts_as_success(tmp_path, monkeypatch):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, returncode=1, stdout="", stderr="warning: minor issue")

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", fake_run)

    archive = tmp_path / "pack.zip"
    archive.write_bytes(b"fake")
    dest = tmp_path / "dest"
    dest.mkdir()

    unit = IntakeUnit(kind=IntakeKind.SINGLE_ARCHIVE, display_name="pack", sources=(_sf(archive),))
    result = extract_unit(unit, dest, tmp_path / "scratch")

    assert result.success
    assert result.operations[0].detail is not None
    assert "warning" in result.operations[0].detail


def test_rar_dispatch_command_construction(tmp_path, monkeypatch):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", fake_run)

    part1 = tmp_path / "Set.part1.rar"
    part2 = tmp_path / "Set.part2.rar"
    part1.write_bytes(b"a")
    part2.write_bytes(b"b")
    parts = (_sf(part1), _sf(part2))
    group = MultipartGroup(
        convention=ArchiveConvention.PART_N_RAR,
        base_name="Set",
        parts=parts,
        part_numbers=(1, 2),
        is_complete=True,
        missing_numbers=(),
    )
    unit = IntakeUnit(kind=IntakeKind.MULTIPART_ARCHIVE_GROUP, display_name="Set", sources=parts, multipart=group)
    dest = tmp_path / "dest"
    dest.mkdir()

    result = extract_unit(unit, dest, tmp_path / "scratch")

    assert result.success
    assert len(calls) == 1
    cmd = calls[0]
    assert cmd[0] == "unrar"
    assert str(part1) in cmd  # dispatched using the first part, not part2
    assert str(part2) not in cmd


def test_every_extract_call_in_a_unit_gets_the_budget_it_was_given(tmp_path, monkeypatch):
    # The budget is threaded as an argument rather than read from a
    # module constant, so it has to actually reach the subprocess for
    # every kind of unit - including each volume of a multi-volume set,
    # which is one spanning call, and a DASH_DASH_NNN group, which
    # extracts a scratch file it reassembled first.
    seen = []
    real_run = subprocess.run

    def record(cmd, **kwargs):
        seen.append(kwargs["timeout"])
        return real_run(cmd, **kwargs)

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", record)

    archive = tmp_path / "pack.zip"
    _make_zip(archive, {"model.stl": b"solid fake"})
    dest = tmp_path / "dest"
    dest.mkdir()
    unit = IntakeUnit(kind=IntakeKind.SINGLE_ARCHIVE, display_name="pack", sources=(_sf(archive),))

    result = extract_unit(unit, dest, tmp_path / "scratch", timeout_seconds=4242)

    assert result.success
    assert seen == [4242]


def test_extract_unit_defaults_to_the_base_budget(tmp_path, monkeypatch):
    # Callers that do not care (and every existing test) keep today's
    # behaviour without passing anything.
    seen = []
    real_run = subprocess.run

    def record(cmd, **kwargs):
        seen.append(kwargs["timeout"])
        return real_run(cmd, **kwargs)

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", record)

    archive = tmp_path / "pack.zip"
    _make_zip(archive, {"model.stl": b"solid fake"})
    dest = tmp_path / "dest"
    dest.mkdir()
    unit = IntakeUnit(kind=IntakeKind.SINGLE_ARCHIVE, display_name="pack", sources=(_sf(archive),))

    extract_unit(unit, dest, tmp_path / "scratch")

    assert seen == [EXTRACTION_TIMEOUT_SECONDS]


def test_a_timeout_is_carried_out_of_extract_unit_not_flattened_to_a_string(tmp_path, monkeypatch):
    def always_times_out(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", always_times_out)

    archive = tmp_path / "pack.zip"
    _make_zip(archive, {"model.stl": b"solid fake"})
    dest = tmp_path / "dest"
    dest.mkdir()
    unit = IntakeUnit(kind=IntakeKind.SINGLE_ARCHIVE, display_name="pack", sources=(_sf(archive),))

    result = extract_unit(unit, dest, tmp_path / "scratch")

    assert not result.success
    assert result.timed_out


def test_loose_sources_are_copied_through_the_copy_helper(tmp_path, monkeypatch):
    # These copies read from stl_dl, and the unit deletes those same
    # sources afterwards. copy_file_range would leave a .fuse_hidden*
    # artifact IN stl_dl, where nothing sweeps - and runner's
    # _rmtree_or_gone raises when a source directory survives, so a
    # directory source would fail the unit outright.
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    model = src_dir / "this_model.3mf"
    model.write_bytes(b"3mf-bytes")
    folder = src_dir / "extras"
    folder.mkdir()
    (folder / "readme.txt").write_bytes(b"notes")

    files, trees = [], []
    real_copy_file, real_copy_tree = copying.copy_file, copying.copy_tree

    def spy_copy_file(source, destination):
        files.append(Path(source).name)
        return real_copy_file(source, destination)

    def spy_copy_tree(source, destination):
        trees.append(Path(source).name)
        return real_copy_tree(source, destination)

    monkeypatch.setattr("omnichest3d.execution.dispatch.copy_file", spy_copy_file)
    monkeypatch.setattr("omnichest3d.execution.dispatch.copy_tree", spy_copy_tree)

    dest = tmp_path / "dest"
    dest.mkdir()
    unit = IntakeUnit(
        kind=IntakeKind.LOOSE_FILE_GROUP,
        display_name="this_model",
        sources=(
            _sf(model),
            SourceFile(name=folder.name, path=folder, size_bytes=0, ext="", is_dir=True),
        ),
    )
    result = extract_unit(unit, dest, tmp_path / "scratch")

    assert result.success
    assert files == ["this_model.3mf"]
    assert trees == ["extras"]
    assert (dest / "extras" / "readme.txt").read_bytes() == b"notes"


def test_a_duplicate_pairs_folder_is_copied_through_the_copy_helper(tmp_path, monkeypatch):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    folder = src_dir / "Stillwood Forest Rose"
    folder.mkdir()
    (folder / "model.stl").write_bytes(b"folder-content")
    archive = src_dir / "Stillwood Forest Rose.zip"
    archive.write_bytes(b"zip-bytes-never-copied")

    trees = []
    real_copy_tree = copying.copy_tree

    def spy_copy_tree(source, destination):
        trees.append(Path(source).name)
        return real_copy_tree(source, destination)

    monkeypatch.setattr("omnichest3d.execution.dispatch.copy_tree", spy_copy_tree)

    dest = tmp_path / "dest"
    dest.mkdir()
    unit = IntakeUnit(
        kind=IntakeKind.DUPLICATE_PAIR,
        display_name="Stillwood Forest Rose",
        sources=(
            SourceFile(name=folder.name, path=folder, size_bytes=0, ext="", is_dir=True),
            _sf(archive),
        ),
    )
    result = extract_unit(unit, dest, tmp_path / "scratch")

    assert result.success
    assert trees == ["Stillwood Forest Rose"]


def _split_zip(src_dir: Path, base: str, files: dict[str, bytes]) -> list[Path]:
    """A REAL PKZIP spanned set, built with `zip -s`.

    Not constructed by hand, and the difference matters: a spanned set is
    one zip stream cut at volume boundaries, but `zip` also writes
    disk-number fields into the central directory, and without those
    7-Zip reads the last piece as a truncated standalone archive rather
    than following the volumes. A hand-cut fixture was tried first and
    silently produced 2 of 7 files.
    """
    tree = src_dir / "tree"
    for name, data in files.items():
        target = tree / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    subprocess.run(
        ["zip", "-q", "-s", "1m", "-r", str(src_dir / f"{base}.zip"), "."],
        cwd=tree, check=True, capture_output=True,
    )
    return sorted(src_dir.glob(f"{base}.z*"))


def _split_zip_unit(volumes: list[Path], base: str) -> IntakeUnit:
    """Volumes ordered the way group_and_verify orders them: the `.zip`
    first when it is there, then .z01, .z02, ..."""
    ordered = sorted(volumes, key=lambda p: 0 if p.suffix.lower() == ".zip" else int(p.suffix[2:]))
    parts = tuple(_sf(v) for v in ordered)
    numbers = tuple(0 if p.name.lower().endswith(".zip") else int(p.name.rsplit(".z", 1)[1]) for p in ordered)
    group = MultipartGroup(
        convention=ArchiveConvention.SPLIT_ZIP,
        base_name=base,
        parts=parts,
        part_numbers=numbers,
        is_complete=numbers == tuple(range(0, len(numbers))),
        missing_numbers=() if numbers[0] == 0 else (0,),
    )
    return IntakeUnit(kind=IntakeKind.MULTIPART_ARCHIVE_GROUP, display_name=base, sources=parts, multipart=group)


@pytest.mark.skipif(shutil.which("zip") is None, reason="needs `zip` to build a real spanned set")
def test_a_complete_spanned_zip_extracts(tmp_path):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    payload = {f"Pack/model{i}.stl": os.urandom(400_000) for i in range(1, 9)}
    volumes = _split_zip(src_dir, "Undead Army", payload)
    assert len(volumes) >= 3, "expected zip -s to actually split into several volumes"

    dest = tmp_path / "dest"
    dest.mkdir()
    result = extract_unit(_split_zip_unit(volumes, "Undead Army"), dest, tmp_path / "scratch")

    assert result.success
    assert not result.missing_files
    for name, data in payload.items():
        assert (dest / name).read_bytes() == data


@pytest.mark.skipif(shutil.which("zip") is None, reason="needs `zip` to build a real spanned set")
def test_a_spanned_zip_whose_final_volume_is_gone_lands_as_a_partial(tmp_path):
    """The real case off the library share, in miniature. `All_Undead_
    Army_75mm.z01`/`.z02` had lost their `.zip` years ago; 7-Zip still
    recovered 201 of 201 files, failing only on the one running into the
    volume that is gone. The whole unit used to be refused - and before
    that, was never even classified as an archive.
    """
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    payload = {f"Pack/model{i}.stl": os.urandom(400_000) for i in range(1, 9)}
    volumes = _split_zip(src_dir, "Undead Army", payload)
    head = next(v for v in volumes if v.suffix.lower() == ".zip")
    head.unlink()
    volumes = [v for v in volumes if v != head]

    dest = tmp_path / "dest"
    dest.mkdir()
    result = extract_unit(_split_zip_unit(volumes, "Undead Army"), dest, tmp_path / "scratch")

    assert result.success, "a headless spanned set must not be thrown away whole"
    survivors = {p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()}
    assert len(survivors) >= len(payload) - 1
    # Whatever did not survive is RECORDED, not silently absent.
    for missing in result.missing_files:
        assert missing.relative_path not in survivors


# --- a volume that is not there is never a partial accept

RAR_FIXTURES = Path(__file__).parent / "rar_volume_fixtures"


def _rar_set_unit(folder: Path, volumes: list[str]) -> IntakeUnit:
    parts = []
    for name in volumes:
        target = folder / name
        shutil.copyfile(RAR_FIXTURES / name, target)
        parts.append(_sf(target))
    group = MultipartGroup(
        convention=ArchiveConvention.PART_N_RAR,
        base_name="tithe",
        parts=tuple(parts),
        part_numbers=tuple(range(1, len(parts) + 1)),
        is_complete=True,
        missing_numbers=(),
    )
    return IntakeUnit(
        kind=IntakeKind.MULTIPART_ARCHIVE_GROUP, display_name="tithe", sources=group.parts, multipart=group
    )


def test_cannot_find_volume_is_never_a_partial_accept(tmp_path):
    """`unrar x` on parts 1-2 of 3 extracts what it can, says `Cannot find
    volume tithe.part3.rar` and exits 6. Reconciled against the listing
    that used to come out as a partial pack missing one file - and a
    partial accept deletes the volumes present. A missing volume is not
    damage: the unit fails, and the sources stay."""
    src = tmp_path / "src"
    src.mkdir()
    dest = tmp_path / "dest"
    dest.mkdir()
    result = extract_unit(_rar_set_unit(src, ["tithe.part1.rar", "tithe.part2.rar"]), dest, tmp_path / "scratch")

    assert not result.success
    assert not result.missing_files
    assert "Cannot find volume" in result.error_detail
    assert "downloads stay in stl_dl" in result.error_detail


def test_the_whole_rar_set_still_extracts(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    dest = tmp_path / "dest"
    dest.mkdir()
    unit = _rar_set_unit(src, ["tithe.part1.rar", "tithe.part2.rar", "tithe.part3.rar"])
    result = extract_unit(unit, dest, tmp_path / "scratch")
    assert result.success
    assert (dest / "Pack" / "Fusilier-PoseA.stl").stat().st_size == 12000


@pytest.mark.skipif(shutil.which("zip") is None, reason="needs `zip` to build a real spanned set")
def test_a_spanned_zip_missing_a_data_volume_is_never_a_partial_accept(tmp_path):
    """Unlike the headless set below, which is the deliberate partial: a
    set whose `.z03` is not here has its directory and every name, and
    7-Zip says `Missing volume : X.z03`. The words mean what they say."""
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    payload = {f"Pack/model{i}.stl": os.urandom(400_000) for i in range(1, 9)}
    volumes = _split_zip(src_dir, "Undead Army", payload)
    last_data = max(v for v in volumes if v.suffix.lower() != ".zip")
    last_data.unlink()
    volumes = [v for v in volumes if v != last_data]

    dest = tmp_path / "dest"
    dest.mkdir()
    result = extract_unit(_split_zip_unit(volumes, "Undead Army"), dest, tmp_path / "scratch")

    assert not result.success
    assert not result.missing_files
    assert "Missing volume" in result.error_detail


RAR4_SIGNATURE = b"Rar!\x1a\x07\x00"


def _numbered_split(src_dir: Path, base: str, payload: bytes) -> tuple[SourceFile, ...]:
    """`base.001` / `base.002` - a raw byte split, which is what BOTH a
    7-Zip multi-volume set and somebody's hand-split rar look like."""
    midpoint = len(payload) // 2
    for suffix, chunk in (("001", payload[:midpoint]), ("002", payload[midpoint:])):
        (src_dir / f"{base}.{suffix}").write_bytes(chunk)
    return tuple(_sf(p) for p in sorted(src_dir.glob(f"{base}.0*")))


def _split_group(parts: tuple[SourceFile, ...], base_name: str) -> IntakeUnit:
    group = MultipartGroup(
        convention=ArchiveConvention.SEVEN_Z_NATIVE,
        base_name=base_name,
        parts=parts,
        part_numbers=tuple(range(1, len(parts) + 1)),
        is_complete=True,
        missing_numbers=(),
    )
    return IntakeUnit(
        kind=IntakeKind.MULTIPART_ARCHIVE_GROUP, display_name=base_name, sources=parts, multipart=group
    )


def test_a_numbered_split_of_rar_content_is_reassembled_and_given_to_unrar(tmp_path, monkeypatch):
    """Real failure: `Jan Snow 1-10.zip and render image.rar .001/.002`
    is an ordinary solid RAR4 raw-split in two, so it matched the
    `name.NNN` convention and was handed to 7z - which listed all 112
    entries perfectly and then failed every one of them with
    "Unsupported Method", exit 2. This 7-Zip has the Rar format handlers
    but NO Rar codec (`7z i`), so it can read a rar and can never
    extract one. `unrar t` on the same bytes: All OK.

    The payload's own signature has to decide, because the numbering
    says nothing: 7-Zip's multi-volume format is the same raw split.
    """
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    payload = RAR4_SIGNATURE + os.urandom(4000)
    parts = _numbered_split(src_dir, "Pack.rar", payload)
    unit = _split_group(parts, "Pack.rar")

    called = {}

    def _fake_extract_rar(archive, dest, timeout_seconds=EXTRACTION_TIMEOUT_SECONDS):
        called["path"] = archive
        called["bytes"] = archive.read_bytes()
        return dispatch_mod.ExtractResult(success=True, warning=False, exit_code=0, stdout="", stderr="")

    monkeypatch.setattr(dispatch_mod, "extract_rar", _fake_extract_rar)
    monkeypatch.setattr(
        dispatch_mod, "extract_7z", lambda *a, **k: pytest.fail("7z was asked to extract a rar")
    )

    dest = tmp_path / "dest"
    dest.mkdir()
    result = extract_unit(unit, dest, tmp_path / "scratch")

    assert result.success
    # unrar cannot open a `.001`, so it is handed the whole archive,
    # reassembled in the parts' own order.
    assert called["bytes"] == payload
    assert [op.op for op in result.operations] == ["concat", "extract", "cleanup"]
    # And the 2.3 GB-class scratch copy does not survive the unit.
    assert not called["path"].exists()


def test_a_numbered_split_that_is_not_rar_still_goes_to_7z(tmp_path, monkeypatch):
    """The discriminator is the signature, not the presence of a split:
    a 7-Zip multi-volume set is the same shape on disk and must keep
    going to 7z, un-reassembled."""
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    parts = _numbered_split(src_dir, "Pack.7z", b"7z\xbc\xaf\x27\x1c" + os.urandom(4000))
    unit = _split_group(parts, "Pack.7z")

    seen = {}
    monkeypatch.setattr(
        dispatch_mod, "extract_rar", lambda *a, **k: pytest.fail("unrar was asked to extract a 7z")
    )

    def _fake_extract_7z(archive, dest, timeout_seconds=EXTRACTION_TIMEOUT_SECONDS):
        seen["path"] = archive
        return dispatch_mod.ExtractResult(success=True, warning=False, exit_code=0, stdout="", stderr="")

    monkeypatch.setattr(dispatch_mod, "extract_7z", _fake_extract_7z)

    dest = tmp_path / "dest"
    dest.mkdir()
    result = extract_unit(unit, dest, tmp_path / "scratch")

    assert result.success
    # Pointed at volume 1 where it lies, with no reassembly at all.
    assert seen["path"] == parts[0].path
    assert [op.op for op in result.operations] == ["extract"]
