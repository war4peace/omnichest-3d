import subprocess
import zipfile

import pytest

from tests.unit.mac_files import fork
from omnichest3d.execution.dispatch import ExecutionOp

from omnichest3d.execution.nested_archives import extract_nested_archives


def _zip(path, entries):
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


def test_nested_zip_extracted_into_named_subfolder_and_removed(tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    _zip(dest / "Non Supported.zip", {"model.stl": b"content"})

    result = extract_nested_archives(dest)

    assert result.success
    assert (dest / "Non Supported" / "model.stl").read_bytes() == b"content"
    assert not (dest / "Non Supported.zip").exists()


def test_multiple_sibling_nested_archives_each_get_own_subfolder(tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    _zip(dest / "Images.zip", {"cover.png": b"img"})
    _zip(dest / "One Piece.zip", {"model.stl": b"one-piece"})

    result = extract_nested_archives(dest)

    assert result.success
    assert (dest / "Images" / "cover.png").read_bytes() == b"img"
    assert (dest / "One Piece" / "model.stl").read_bytes() == b"one-piece"


def test_self_wrapped_inner_archive_gets_compacted(tmp_path):
    # The inner archive wraps its own content in a folder matching its
    # own name (the same redundant-wrapper pattern top-level packs have)
    # - compact_destination must collapse it, same as it would for any
    # other pack.
    dest = tmp_path / "dest"
    dest.mkdir()
    _zip(dest / "Non Supported.zip", {"Non Supported/model.stl": b"wrapped"})

    result = extract_nested_archives(dest)

    assert result.success
    assert (dest / "Non Supported" / "model.stl").read_bytes() == b"wrapped"
    assert not (dest / "Non Supported" / "Non Supported").exists()


def test_doubly_nested_archive_extracted_across_rounds(tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    inner_dir = tmp_path / "inner_src"
    inner_dir.mkdir()
    _zip(inner_dir / "deepest.zip", {"model.stl": b"deep"})
    with zipfile.ZipFile(dest / "outer.zip", "w") as zf:
        zf.write(inner_dir / "deepest.zip", "deepest.zip")

    result = extract_nested_archives(dest)

    assert result.success
    assert (dest / "outer" / "deepest" / "model.stl").read_bytes() == b"deep"
    assert not (dest / "outer.zip").exists()
    assert not (dest / "outer" / "deepest.zip").exists()


def test_sibling_stem_collision_gets_disambiguated(tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    _zip(dest / "Foo.zip", {"from_zip.stl": b"z"})
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    payload = src_dir / "from_7z.stl"
    payload.write_bytes(b"s")
    subprocess.run(["7z", "a", str(dest / "Foo.7z"), str(payload)], check=True, capture_output=True)

    result = extract_nested_archives(dest)

    assert result.success
    assert (dest / "Foo").is_dir()
    assert (dest / "Foo (zip)").is_dir() or (dest / "Foo (7z)").is_dir()
    all_stls = {p.name for p in dest.rglob("*.stl")}
    assert all_stls == {"from_zip.stl", "from_7z.stl"}


def test_inner_extraction_failure_fails_the_whole_result(tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "corrupt.zip").write_bytes(b"not actually a zip file")

    result = extract_nested_archives(dest)

    assert not result.success
    assert "extraction failed" in result.error_detail


def test_no_nested_archives_is_a_clean_noop(tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "model.stl").write_bytes(b"plain")

    result = extract_nested_archives(dest)

    assert result.success
    assert result.operations == []


def test_nested_extraction_uses_the_budget_it_is_given(tmp_path, monkeypatch):
    # An inner archive is by definition smaller than the container it
    # came out of, so the unit's budget is a safe bound for each round -
    # but it has to actually be passed down.
    seen = []
    real_run = subprocess.run

    def record(cmd, **kwargs):
        seen.append(kwargs["timeout"])
        return real_run(cmd, **kwargs)

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", record)

    dest = tmp_path / "dest"
    dest.mkdir()
    _zip(dest / "Inner.zip", {"model.stl": b"content"})

    result = extract_nested_archives(dest, timeout_seconds=777)

    assert result.success
    assert seen == [777]


def test_a_nested_timeout_is_reported_as_a_timeout(tmp_path, monkeypatch):
    def always_times_out(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr("omnichest3d.execution.archive_tools.subprocess.run", always_times_out)

    dest = tmp_path / "dest"
    dest.mkdir()
    _zip(dest / "Inner.zip", {"model.stl": b"content"})

    result = extract_nested_archives(dest)

    assert not result.success
    assert result.timed_out


def test_an_inner_archives_shadow_tree_is_stripped(tmp_path):
    # The inner tree gets its own strip, beside its own
    # make_tree_writable/compact_destination - otherwise a Finder-made
    # archive nested inside another one reintroduces everything the
    # outer strip removed.
    dest = tmp_path / "dest"
    dest.mkdir()
    _zip(
        dest / "Inner.zip",
        {"Parts/model.stl": b"real model", "__MACOSX/Parts/._model.stl": fork(4)},
    )

    result = extract_nested_archives(dest)

    assert result.success
    assert (dest / "Inner" / "model.stl").read_bytes() == b"real model"
    assert not (dest / "Inner" / "__MACOSX").exists()


def test_an_inner_archives_symlinks_are_removed(tmp_path):
    """The runner sweeps the outer tree before this pass runs, so each
    inner archive's links are swept as it opens."""
    secret = tmp_path / "secret.db"
    secret.write_bytes(b"SECRET")
    dest = tmp_path / "dest"
    dest.mkdir()
    with zipfile.ZipFile(dest / "Inner.zip", "w") as zf:
        zf.writestr("Parts/model.stl", b"real model")
        zf.writestr("Parts/other.stl", b"another model")
        link = zipfile.ZipInfo("Parts/leak.stl")
        link.create_system = 3
        link.external_attr = 0xA1ED0000  # a symlink, as `zip -y` stores one
        zf.writestr(link, str(secret))

    result = extract_nested_archives(dest)

    assert result.success
    assert sorted(p.name for p in (dest / "Inner").iterdir()) == ["model.stl", "other.stl"]
    assert secret.read_bytes() == b"SECRET"
    assert ExecutionOp("cleanup", dest / "Inner", None, detail="1 symbolic link(s) removed") in result.operations


# --- a set of volumes inside a download -------


def _rar_volumes(folder, name, entries, *, volume="10k"):
    """A real RAR5 set split into volumes of `volume`, `name.partN.rar`
    in `folder`, from `entries` under a folder of the set's name - the
    shape of the B3DWARF Neptune download's inner set."""
    import os

    work = folder.parent / f".src-{name}"
    for relative, data in entries.items():
        (work / name / relative).parent.mkdir(parents=True, exist_ok=True)
        (work / name / relative).write_bytes(data)
    subprocess.run(
        ["rar", "a", "-ma5", "-m0", f"-v{volume}", "-idq", "-r", str(folder / f"{name}.rar"), name],
        cwd=work,
        check=True,
        capture_output=True,
    )
    return sorted(folder.glob(f"{name}.part*.rar")), os.urandom


def test_a_set_of_rar_volumes_inside_opens_once_and_every_volume_goes(tmp_path):
    """Part 1 is opened and unrar follows it into part 2; part 2 must
    not be opened alone too, and refused - "You need to start extraction
    from a previous volume"."""
    import os

    dest = tmp_path / "dest"
    dest.mkdir()
    boot = os.urandom(25_000)  # incompressible, so it spans the volumes
    volumes, _ = _rar_volumes(
        dest, "Neptune (Stl Pre Supported)", {"Lower Body/L Boot-Legs-R Boot.stl": boot, "Head.stl": b"solid"}
    )
    assert len(volumes) >= 3

    result = extract_nested_archives(dest)

    assert result.success, result.error_detail
    opened = dest / "Neptune (Stl Pre Supported)"
    assert (opened / "Lower Body" / "L Boot-Legs-R Boot.stl").read_bytes() == boot
    assert (opened / "Head.stl").read_bytes() == b"solid"
    assert not any(dest.glob("*.rar"))
    assert [op.op for op in result.operations].count("extract") == 1
    removed = [op.source for op in result.operations if op.detail == "nested archive removed after extraction"]
    assert sorted(removed) == volumes
    assert not any(p.name.startswith(".omnichest-nested-") for p in dest.iterdir())


def test_a_set_beside_single_archives_opens_beside_them(tmp_path):
    import os

    dest = tmp_path / "dest"
    dest.mkdir()
    _zip(dest / "Non Supported.zip", {"model.stl": b"plain"})
    _rar_volumes(dest, "Pre Supported", {"big.stl": os.urandom(25_000)})

    result = extract_nested_archives(dest)

    assert result.success, result.error_detail
    assert (dest / "Non Supported" / "model.stl").read_bytes() == b"plain"
    assert (dest / "Pre Supported" / "big.stl").is_file()
    assert sorted(p.name for p in dest.iterdir()) == ["Non Supported", "Pre Supported"]


def test_a_set_missing_a_volume_fails_naming_it_and_removes_nothing(tmp_path):
    import os

    dest = tmp_path / "dest"
    dest.mkdir()
    volumes, _ = _rar_volumes(dest, "Pre Supported", {"big.stl": os.urandom(25_000)})
    volumes[1].unlink()

    result = extract_nested_archives(dest)

    assert not result.success
    assert result.error_detail == (
        "a set of volumes inside the download, Pre Supported, is missing volume(s) 2"
    )
    assert all(v.exists() for v in volumes if v != volumes[1])


def test_a_lone_numbered_file_is_not_taken_for_a_set(tmp_path):
    """`name.001` is a 7-Zip numbering, but no archive extension is in
    it: a pack's own file of that shape is left as it always was."""
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "layer.001").write_bytes(b"not an archive")

    result = extract_nested_archives(dest)

    assert result.success
    assert (dest / "layer.001").read_bytes() == b"not an archive"


# --- archives named like a set, each whole -----


def _whole(folder, name, entries):
    """A whole archive of its own under `name`, made by the tool its
    extension names: never a volume, whatever the name says."""
    ext = name.rsplit(".", 1)[1]
    if ext == "zip":
        _zip(folder / name, entries)
        return
    work = folder.parent / f".src-{name}"
    for relative, data in entries.items():
        (work / relative).parent.mkdir(parents=True, exist_ok=True)
        (work / relative).write_bytes(data)
    tool = ["rar", "a", "-ma5", "-idq"] if ext == "rar" else ["7z", "a", "-bd"]
    subprocess.run([*tool, str(folder / name), *sorted(entries)], cwd=work, check=True, capture_output=True)


def test_two_whole_rars_named_part1_and_part2_each_open_into_a_folder_of_their_own(tmp_path):
    """Grouped on names, part 1 was opened, unrar never needed part 2,
    and both went - `body.stl` with them."""
    dest = tmp_path / "dest"
    dest.mkdir()
    _whole(dest, "Dragon.part1.rar", {"head.stl": b"head"})
    _whole(dest, "Dragon.part2.rar", {"body.stl": b"body"})

    result = extract_nested_archives(dest)

    assert result.success, result.error_detail
    assert (dest / "Dragon.part1" / "head.stl").read_bytes() == b"head"
    assert (dest / "Dragon.part2" / "body.stl").read_bytes() == b"body"
    assert not any(dest.glob("*.rar"))


@pytest.mark.parametrize(
    ("first", "second"),
    [(f"Dragon--001.{ext}", f"Dragon--002.{ext}") for ext in ("rar", "7z", "zip")],
)
def test_two_whole_archives_named_dash_dash_each_open_into_a_folder_of_their_own(tmp_path, first, second):
    """Joined as a byte split, the RARs and the 7z archives extracted as
    the first alone, exit 0, and the zips failed the download."""
    dest = tmp_path / "dest"
    dest.mkdir()
    _whole(dest, first, {"head.stl": b"head"})
    _whole(dest, second, {"body.stl": b"body"})

    result = extract_nested_archives(dest)

    assert result.success, result.error_detail
    assert (dest / first.rsplit(".", 1)[0] / "head.stl").read_bytes() == b"head"
    assert (dest / second.rsplit(".", 1)[0] / "body.stl").read_bytes() == b"body"


@pytest.mark.parametrize(("archive", "beside"), [("Dragon.rar", "Dragon.r00"), ("Dragon.zip", "Dragon.z01")])
def test_a_whole_archive_beside_a_file_named_like_its_next_volume_leaves_that_file(tmp_path, archive, beside):
    dest = tmp_path / "dest"
    dest.mkdir()
    _whole(dest, archive, {"head.stl": b"head"})
    (dest / beside).write_bytes(b"the author's own file")

    result = extract_nested_archives(dest)

    assert result.success, result.error_detail
    assert (dest / "Dragon" / "head.stl").read_bytes() == b"head"
    assert (dest / beside).read_bytes() == b"the author's own file"
