"""A set of volumes is a set by its files' own word
(discovery/volume_sets.py): the names propose, and a set stands unless
one of its files denies it. Real sets are made with the tools that make
them - rar, zip, 7z - and the false ones are whole archives under a
set's names, the reviewer's shapes."""

from __future__ import annotations

import dataclasses
import os
import subprocess
import zipfile
from pathlib import Path

import pytest

from omnichest3d.discovery import volume_sets
from omnichest3d.discovery.models import ArchiveConvention, SourceFile
from omnichest3d.discovery.multipart import group_and_verify
from omnichest3d.discovery.zip_end import read_zip_end


def _files(folder: Path) -> list[SourceFile]:
    return [
        SourceFile(name=p.name, path=p, size_bytes=p.stat().st_size, ext=p.suffix.lstrip(".").lower())
        for p in sorted(folder.iterdir())
        if p.is_file()
    ]


def _sets(folder: Path) -> dict[str, list[str]]:
    groups, _consumed = volume_sets.group(_files(folder))
    return {base: [part.name for part in found.parts] for (_conv, base), found in groups.items()}


def _work(tmp_path: Path, name: str, size: int = 50_000) -> Path:
    work = tmp_path / f"work-{name}"
    work.mkdir()
    (work / f"{name}.stl").write_bytes(os.urandom(size))
    return work


def _rar(tmp_path: Path, out: Path, *, volume: str | None = None, flags: tuple[str, ...] = ()) -> None:
    work = _work(tmp_path, out.stem)
    split = [f"-v{volume}"] if volume else []
    subprocess.run(
        ["rar", "a", "-ma5", "-m0", "-idq", *split, *flags, str(out), f"{out.stem}.stl"],
        cwd=work,
        check=True,
        capture_output=True,
    )


def _zip(out: Path, data: bytes = b"solid x\nendsolid x\n") -> None:
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("model.stl", data)


def _seven_z(tmp_path: Path, out: Path, *, volume: str | None = None) -> None:
    work = _work(tmp_path, out.name.split(".")[0] + out.suffix.replace(".", "-"))
    split = [f"-v{volume}"] if volume else []
    subprocess.run(["7z", "a", "-bd", "-mx0", *split, str(out), "."], cwd=work, check=True, capture_output=True)


def _spanned(tmp_path: Path, out: Path) -> None:
    """A real spanned set of two `.zNN` volumes and its `.zip`."""
    work = _work(tmp_path, out.stem, 150_000)
    subprocess.run(
        ["zip", "-q", "-0", "-s", "64k", str(out), f"{out.stem}.stl"], cwd=work, check=True, capture_output=True
    )


@pytest.fixture
def folder(tmp_path):
    made = tmp_path / "folder"
    made.mkdir()
    return made


# --- sets that stand ----------------------------------------------------------------


def test_a_real_rar_set_stands(tmp_path, folder):
    _rar(tmp_path, folder / "Dragon.rar", volume="20k")
    assert _sets(folder) == {"Dragon": ["Dragon.part1.rar", "Dragon.part2.rar", "Dragon.part3.rar"]}


def test_a_rar_set_still_arriving_stands_for_the_pre_check_to_hold(tmp_path, folder):
    """A volume cut short gives no end header, and a volume not yet
    written gives no header at all: no answer is never "no", so the set
    stands and completeness says what is missing."""
    _rar(tmp_path, folder / "Dragon.rar", volume="20k")
    second = folder / "Dragon.part2.rar"
    second.write_bytes(second.read_bytes()[:5_000])
    (folder / "Dragon.part3.rar").write_bytes(b"\0" * 20_000)
    assert _sets(folder) == {"Dragon": ["Dragon.part1.rar", "Dragon.part2.rar", "Dragon.part3.rar"]}


def test_a_rar_set_with_encrypted_headers_stands(tmp_path, folder):
    _rar(tmp_path, folder / "Secret.rar", volume="20k", flags=("-hpsecret",))
    assert list(_sets(folder)) == ["Secret"]


def test_a_real_spanned_zip_stands(tmp_path, folder):
    _spanned(tmp_path, folder / "Army.zip")
    assert _sets(folder) == {"Army": ["Army.zip", "Army.z01", "Army.z02"]}
    assert read_zip_end(folder / "Army.zip").this_disk == 2


def test_a_spanned_zip_without_its_zip_stands(tmp_path, folder):
    """The one incompleteness the run takes on purpose: nothing is left
    to ask, so the set is left as it was."""
    _spanned(tmp_path, folder / "Army.zip")
    (folder / "Army.zip").unlink()
    assert _sets(folder) == {"Army": ["Army.z01", "Army.z02"]}


def test_a_real_7z_split_stands(tmp_path, folder):
    _seven_z(tmp_path, folder / "Topaz.7z", volume="20k")
    assert _sets(folder) == {"Topaz.7z": ["Topaz.7z.001", "Topaz.7z.002", "Topaz.7z.003"]}


def test_a_lone_whole_7z_named_001_stays_a_set_of_one(tmp_path, folder):
    """7-Zip writes `x.7z.001` alone for an archive smaller than one
    volume, and only as a set of one is it read at all."""
    _seven_z(tmp_path, folder / "Small.7z", volume="10m")
    assert _sets(folder) == {"Small.7z": ["Small.7z.001"]}


def test_a_real_byte_split_stands(folder):
    blob = folder / "whole.zip"
    _zip(blob, os.urandom(30_000))
    data = blob.read_bytes()
    blob.unlink()
    (folder / "Derek--001.zip").write_bytes(data[: len(data) // 2])
    (folder / "Derek--002.zip").write_bytes(data[len(data) // 2 :])
    assert _sets(folder) == {"Derek.zip": ["Derek--001.zip", "Derek--002.zip"]}


# --- sets their files deny ----------------------------------------------------------


def test_two_whole_rars_named_part1_and_part2_are_no_set(tmp_path, folder):
    _rar(tmp_path, folder / "Dragon.part1.rar")
    _rar(tmp_path, folder / "Dragon.part2.rar")
    groups, consumed = volume_sets.group(_files(folder))
    assert groups == {} and consumed == set()


def test_a_whole_rar_named_part2_alone_is_no_set(tmp_path, folder):
    _rar(tmp_path, folder / "Dragon.part2.rar")
    assert _sets(folder) == {}


def test_a_volume_whose_header_numbers_it_otherwise_denies_the_set(tmp_path, folder):
    _rar(tmp_path, folder / "One.rar", volume="20k")
    _rar(tmp_path, folder / "Two.rar", volume="20k")
    (folder / "One.part2.rar").unlink()
    (folder / "Two.part3.rar").rename(folder / "One.part2.rar")
    groups, _ = group_and_verify(_files(folder))
    assert volume_sets.denial(groups[(ArchiveConvention.PART_N_RAR, "One")]) == (
        "“One.part2.rar” is volume 3 of its archive."
    )
    assert "One" not in _sets(folder)


def test_a_volume_that_says_it_is_the_last_denies_the_set(tmp_path, folder):
    """Volume 2 of a set of two, then volume 3 of another: each header
    numbers its volume as the name does, and the second says no volume
    follows it. (RAR clears the volume mark on a set of one volume, so a
    lone whole archive is turned away by the first rule.)"""
    sets = tmp_path / "sets"
    sets.mkdir()
    _rar(tmp_path, sets / "A.rar", volume="30k")
    _rar(tmp_path, sets / "B.rar", volume="20k")
    assert not (sets / "A.part3.rar").exists() and (sets / "B.part3.rar").exists()
    for source, number in (("A.part1.rar", 1), ("A.part2.rar", 2), ("B.part3.rar", 3)):
        (sets / source).rename(folder / f"Dragon.part{number}.rar")
    groups, _ = group_and_verify(_files(folder))
    assert volume_sets.denial(groups[(ArchiveConvention.PART_N_RAR, "Dragon")]) == (
        "“Dragon.part2.rar” is the last volume of its archive."
    )
    assert _sets(folder) == {}


def _two_sets_of_one_name(tmp_path: Path, folder: Path, names: tuple[str, str]) -> None:
    """Volume 1 of one set beside volume 2 of another, under `names`: two
    posts of one name, saved file by file as a download manager saves the
    second file of a name."""
    sets = tmp_path / "sets"
    sets.mkdir()
    _rar(tmp_path, sets / "P.rar", volume="30k")
    _rar(tmp_path, sets / "Q.rar", volume="30k")
    (sets / "P.part1.rar").rename(folder / names[0])
    (sets / "Q.part2.rar").rename(folder / names[1])


@pytest.mark.parametrize("names", [("Mix.part1.rar", "Mix.part2.rar"), ("Mix.rar", "Mix.r00")])
def test_volumes_of_two_sets_saved_under_one_name_are_no_set(tmp_path, folder, names):
    """Every header numbers its volume as its name does, and neither says
    it is the last: only what each lists tells the two sets apart."""
    _two_sets_of_one_name(tmp_path, folder, names)
    files = _files(folder)
    groups, consumed = volume_sets.group(files)
    assert groups == {} and consumed == set()
    why = f"“{names[0]}” ends inside the file “P.stl”, and “{names[1]}” starts inside “Q.stl”."
    assert [f.apart for f in files] == [why] * 2


def test_a_volume_of_another_set_after_one_that_ends_in_a_whole_file_is_no_set(tmp_path, folder, monkeypatch):
    """One ends between two files and the next starts part-way through
    one: the volume between them is not this one."""
    _two_sets_of_one_name(tmp_path, folder, ("Mix.part1.rar", "Mix.part2.rar"))
    real = volume_sets.list_rar_volume_entries

    def ends_between_files(path):
        return [dataclasses.replace(e, continues=False) if "part1" in path.name else e for e in real(path)]

    monkeypatch.setattr(volume_sets, "list_rar_volume_entries", ends_between_files)
    files = _files(folder)
    assert volume_sets.group(files) == ({}, set())
    assert files[0].apart == "“Mix.part2.rar” does not continue “Mix.part1.rar”."


def test_a_volume_still_arriving_never_denies_its_set(tmp_path, folder):
    """Cut anywhere, its end header too, and padded or not: what a volume
    lists last is then not what it ends in, and no answer is never "no"."""
    _rar(tmp_path, folder / "Dragon.rar", volume="20k")
    for name in ("Dragon.part1.rar", "Dragon.part2.rar", "Dragon.part3.rar"):
        whole = (folder / name).read_bytes()
        for at in (100, len(whole) // 2, *(len(whole) - cut for cut in range(1, 12))):
            for padding in (0, len(whole) - at):
                (folder / name).write_bytes(whole[:at] + b"\0" * padding)
                assert list(_sets(folder)) == ["Dragon"], (name, at, padding)
        (folder / name).write_bytes(whole)


def test_a_set_with_a_volume_missing_is_asked_no_boundary_across_the_gap(tmp_path, folder):
    _rar(tmp_path, folder / "Dragon.rar", volume="20k")
    (folder / "Dragon.part2.rar").unlink()
    assert _sets(folder) == {"Dragon": ["Dragon.part1.rar", "Dragon.part3.rar"]}


def test_a_whole_rar_beside_the_author_s_r00_is_no_set(tmp_path, folder):
    _rar(tmp_path, folder / "Dragon.rar")
    (folder / "Dragon.r00").write_bytes(os.urandom(4_000))
    assert _sets(folder) == {}


def test_a_whole_zip_beside_a_z01_is_no_set(folder):
    _zip(folder / "Dragon.zip")
    (folder / "Dragon.z01").write_bytes(os.urandom(4_000))
    assert read_zip_end(folder / "Dragon.zip").this_disk == 0
    assert _sets(folder) == {}


def test_a_z_volume_past_what_the_zip_counts_denies_the_set(tmp_path, folder):
    _spanned(tmp_path, folder / "Army.zip")
    (folder / "Army.z03").write_bytes(os.urandom(4_000))
    groups, _ = group_and_verify(_files(folder))
    assert volume_sets.denial(groups[(ArchiveConvention.SPLIT_ZIP, "Army")]) == (
        "“Army.z03” does not belong to “Army.zip”."
    )


@pytest.mark.parametrize("ext", ["zip", "rar", "7z"])
def test_two_whole_archives_named_dash_dash_are_no_set(tmp_path, folder, ext):
    for n in (1, 2):
        out = folder / f"Dragon--00{n}.{ext}"
        if ext == "zip":
            _zip(out, os.urandom(1_000))
        elif ext == "rar":
            _rar(tmp_path, out)
        else:
            _seven_z(tmp_path, out)
    assert _sets(folder) == {}


@pytest.mark.parametrize("ext", ["7z", "zip", "rar"])
def test_two_whole_archives_named_001_and_002_are_no_set(tmp_path, folder, ext):
    """7-Zip handed the `.001` opens the `.002` by itself and extracts the
    first archive alone, exit 0: so the first piece is read by its own
    bytes."""
    for n in (1, 2):
        made = tmp_path / f"made-{n}.{ext}"
        if ext == "zip":
            _zip(made, os.urandom(1_000))
        elif ext == "rar":
            _rar(tmp_path, made)
        else:
            _seven_z(tmp_path, made)
        made.rename(folder / f"Dragon.{ext}.00{n}")
    assert _sets(folder) == {}
