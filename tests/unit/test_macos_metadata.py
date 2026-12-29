from pathlib import Path

from tests.unit.mac_files import finder_state, fork
from omnichest3d.macos_metadata import (
    is_macos_metadata_name,
    is_macos_metadata_path,
    strip_macos_metadata,
)


def _file(path: Path, data: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_the_three_real_artifacts_are_recognized():
    assert is_macos_metadata_name("__MACOSX")
    assert is_macos_metadata_name("._Van Rack High Rear.stl")
    assert is_macos_metadata_name(".DS_Store")


def test_ordinary_names_are_not_metadata():
    # Every one of these is an ordinary name, or a near-miss that a
    # sloppier rule would swallow.
    for name in ("Van Rack High Rear.stl", "_img_", "_UNSORTED", ".gitignore", "DS_Store", "_MACOSX"):
        assert not is_macos_metadata_name(name), name


def test_a_real_model_whose_name_merely_contains_dot_underscore_survives():
    """Found in real downloads, before this rule ever ran against it:
    Obi@vox_pro_3D.7z carries two files named `LUX_head._Supported.stl`,
    62 MB each. They are real models. A substring rule would have
    deleted both."""
    assert not is_macos_metadata_name("LUX_head._Supported.stl")
    assert not is_macos_metadata_path("Presupports/Bust/STL/LUX_head._Supported.stl")


def test_a_path_is_metadata_when_any_component_is():
    assert is_macos_metadata_path("__MACOSX/Spare Parts/Lights/._Rear Light Mount.stl")
    assert is_macos_metadata_path("Spare Parts/._Rear Light Mount.stl")
    assert is_macos_metadata_path(Path("Spare Parts/.DS_Store"))
    assert not is_macos_metadata_path("Spare Parts/Lights/Rear Light Mount.stl")


def test_a_macosx_tree_is_removed_whole_and_the_real_tree_is_untouched(tmp_path):
    _file(tmp_path / "__MACOSX/Spare Parts/._Rear Light.stl", fork(324))
    _file(tmp_path / "__MACOSX/._Spare Parts", fork(100))
    _file(tmp_path / "Spare Parts/Rear Light.stl", b"real model")

    result = strip_macos_metadata(tmp_path)

    assert not (tmp_path / "__MACOSX").exists()
    assert (tmp_path / "Spare Parts/Rear Light.stl").read_bytes() == b"real model"
    assert result.files_removed == 2
    assert result.bytes_removed == 424
    # __MACOSX itself and its "Spare Parts" child.
    assert result.dirs_removed == 2


def test_loose_forks_and_ds_store_are_removed_from_the_real_tree(tmp_path):
    # The .DS_Store population found lived here, not in __MACOSX, which
    # is why a __MACOSX-only sweep would have missed it.
    _file(tmp_path / "Lights/Rear Light.stl", b"real model")
    _file(tmp_path / "Lights/._Rear Light.stl", fork())
    _file(tmp_path / "Lights/.DS_Store", finder_state())

    result = strip_macos_metadata(tmp_path)

    assert (tmp_path / "Lights/Rear Light.stl").exists()
    assert not (tmp_path / "Lights/._Rear Light.stl").exists()
    assert not (tmp_path / "Lights/.DS_Store").exists()
    assert result.files_removed == 2
    assert result.dirs_removed == 0


def test_a_directory_left_empty_is_removed_and_its_parent_too(tmp_path):
    _file(tmp_path / "Extras/Previews/._cover.png", fork())

    result = strip_macos_metadata(tmp_path)

    assert not (tmp_path / "Extras").exists()
    assert result.files_removed == 1
    assert result.dirs_removed == 2


def test_a_directory_that_still_holds_something_real_survives(tmp_path):
    _file(tmp_path / "Extras/._cover.png", fork())
    _file(tmp_path / "Extras/cover.png", b"real image")

    result = strip_macos_metadata(tmp_path)

    assert (tmp_path / "Extras/cover.png").exists()
    assert result.dirs_removed == 0


def test_an_empty_directory_we_did_not_empty_is_left_alone(tmp_path):
    # An archive is allowed to ship an empty folder; only directories
    # this sweep emptied are candidates for removal.
    (tmp_path / "Reserved").mkdir()
    _file(tmp_path / "._junk", fork())

    strip_macos_metadata(tmp_path)

    assert (tmp_path / "Reserved").is_dir()


def test_the_root_itself_is_never_removed(tmp_path):
    root = tmp_path / "unit"
    _file(root / "._only.stl", fork())

    result = strip_macos_metadata(root)

    assert root.is_dir()
    assert result.files_removed == 1
    assert result.dirs_removed == 0


def test_a_clean_tree_reports_nothing_removed(tmp_path):
    _file(tmp_path / "Lights/Rear Light.stl", b"real model")

    result = strip_macos_metadata(tmp_path)

    assert result.empty
    assert result.files_removed == 0
    assert result.bytes_removed == 0


def test_an_appledouble_named_directory_is_removed_whole(tmp_path):
    # is_macos_metadata_path calls everything under `._x/` metadata, so
    # the sweeper looks at all of it.
    _file(tmp_path / "._Extras/._inside.stl", fork())

    result = strip_macos_metadata(tmp_path)

    assert not (tmp_path / "._Extras").exists()
    assert result.files_removed == 1
    assert result.dirs_removed == 1


def test_a_real_file_in_an_appledouble_named_directory_is_kept_and_named(tmp_path):
    """The filter hides it, and the sweep keeps it and says so - never a
    real file gone because of the folder it is in."""
    _file(tmp_path / "._Extras/inside.stl", b"solid inside")

    result = strip_macos_metadata(tmp_path)

    assert (tmp_path / "._Extras/inside.stl").read_bytes() == b"solid inside"
    assert result.kept == ("._Extras/inside.stl",)
    assert result.empty


def test_describe_reads_as_a_journal_detail(tmp_path):
    _file(tmp_path / "__MACOSX/._a.stl", fork(5))

    result = strip_macos_metadata(tmp_path)

    assert result.describe() == "macOS metadata removed: 1 file, 1 directory, 5 bytes"


def test_each_file_is_named_just_before_it_goes(tmp_path):
    """A sweep of a pack in the library names each file in the deletions
    log, and `naming` hears of it while it is still there."""
    _file(tmp_path / "__MACOSX/Parts/._Wing.stl", fork(324))
    _file(tmp_path / "Parts/.DS_Store", finder_state())
    _file(tmp_path / "Parts/Wing.stl", b"real model")
    named: list[tuple[str, bool]] = []

    def naming(path: Path) -> None:
        named.append((path.relative_to(tmp_path).as_posix(), path.exists()))

    strip_macos_metadata(tmp_path, naming=naming)

    assert sorted(named) == [("Parts/.DS_Store", True), ("__MACOSX/Parts/._Wing.stl", True)]
    assert not (tmp_path / "__MACOSX").exists() and (tmp_path / "Parts/Wing.stl").exists()


def test_a_dry_run_names_nothing(tmp_path):
    _file(tmp_path / "__MACOSX/._Wing.stl", fork(324))
    _file(tmp_path / "._Wing.stl", fork(50))
    named: list = []

    strip_macos_metadata(tmp_path, dry_run=True, naming=named.append)

    assert named == [] and (tmp_path / "._Wing.stl").exists()


def test_a_dry_run_counts_exactly_what_a_real_one_removes_and_touches_nothing(tmp_path):
    """The two modes are one walk and one predicate, so the file and byte
    counts have to agree exactly. If they ever stop agreeing, the survey
    and the sweep have grown separate ideas of what metadata is - the
    failure this module exists to prevent."""
    for root in (tmp_path / "a", tmp_path / "b"):
        _file(root / "__MACOSX/Parts/._Wing.stl", fork(324))
        _file(root / ".DS_Store", finder_state(100))
        _file(root / "Parts/._Wing.stl", fork(50))
        _file(root / "Parts/Wing.stl", b"real model")

    predicted = strip_macos_metadata(tmp_path / "a", dry_run=True)
    actual = strip_macos_metadata(tmp_path / "b")

    assert predicted.files_removed == actual.files_removed == 3
    assert predicted.bytes_removed == actual.bytes_removed == 474
    # Nothing moved on the dry side, including the junk.
    assert (tmp_path / "a" / "__MACOSX" / "Parts" / "._Wing.stl").is_file()
    assert (tmp_path / "a" / ".DS_Store").is_file()
    assert (tmp_path / "a" / "Parts" / "._Wing.stl").is_file()


def test_a_dry_runs_directory_count_is_a_floor(tmp_path):
    """`Wrapper/` holds nothing but a shadow tree, so a real sweep removes
    it too. The dry run does not predict that, deliberately: `rmdir`'s own
    refusal is what decides emptiness, and there is nothing to refuse
    while the files are still in place."""
    for root in (tmp_path / "a", tmp_path / "b"):
        _file(root / "Wrapper/__MACOSX/._Inner.stl", fork(5))
        _file(root / "Model.stl", b"real model")

    predicted = strip_macos_metadata(tmp_path / "a", dry_run=True)
    actual = strip_macos_metadata(tmp_path / "b")

    assert predicted.dirs_removed == 1  # __MACOSX
    assert actual.dirs_removed == 2  # ... and Wrapper, left empty
    assert not (tmp_path / "b" / "Wrapper").exists()


def test_a_dry_run_issues_no_removal_syscall_at_all(tmp_path, monkeypatch):
    """"Writes nothing" is the whole contract, so it is checked at the
    syscall rather than by looking at the tree afterwards.

    The tree check alone would pass even if a dry run called `rmdir` on
    every directory it visited, because those calls happen to fail while
    the files are still in place. Relying on a refusal is not the same
    thing as not asking - especially over NFS, against the permanent
    library.
    """
    _file(tmp_path / "__MACOSX/Parts/._Wing.stl", fork())
    _file(tmp_path / "Wrapper/__MACOSX/._Inner.stl", fork())
    _file(tmp_path / ".DS_Store", finder_state())
    _file(tmp_path / "Model.stl", b"real model")

    calls: list[tuple[str, str]] = []
    for name in ("unlink", "rmdir"):
        real = getattr(Path, name)

        def spy(self, *args, _name=name, _real=real, **kwargs):
            calls.append((_name, str(self)))
            return _real(self, *args, **kwargs)

        monkeypatch.setattr(Path, name, spy)

    result = strip_macos_metadata(tmp_path, dry_run=True)

    assert result.files_removed == 3
    assert calls == []


# --- opened before it goes ---
#
# The name says what to look at; the content says what goes.


def test_a_real_file_named_like_a_fork_is_kept_and_named(tmp_path, caplog):
    _file(tmp_path / "Parts/._Base.stl", b"solid Base")

    result = strip_macos_metadata(tmp_path)

    assert (tmp_path / "Parts/._Base.stl").read_bytes() == b"solid Base"
    assert result.kept == ("Parts/._Base.stl",) and result.empty
    assert "1 kept, not what its name says: Parts/._Base.stl" in result.describe()
    assert any("its content does not" in r.getMessage() for r in caplog.records)


def test_a_real_file_in_a_macosx_folder_is_kept_with_the_folder(tmp_path):
    _file(tmp_path / "__MACOSX/._Dragon.stl", fork())
    _file(tmp_path / "__MACOSX/Notes/readme.txt", b"print at 0.05 mm")

    result = strip_macos_metadata(tmp_path)

    assert not (tmp_path / "__MACOSX/._Dragon.stl").exists()
    assert (tmp_path / "__MACOSX/Notes/readme.txt").read_bytes() == b"print at 0.05 mm"
    assert result.kept == ("__MACOSX/Notes/readme.txt",)
    assert result.files_removed == 1 and result.dirs_removed == 0


def test_forks_a_windows_extractor_renamed_inside_a_macosx_folder_go(tmp_path):
    """4,398 of one library's forks: `._` turned into `__`, and inside
    `__MACOSX`, where nothing else ever is."""
    _file(tmp_path / "__MACOSX/STL_3d_files/__P51D_wing_R.stl", fork())
    _file(tmp_path / "__MACOSX/STL_3d_files/__.DS_Store", fork())

    result = strip_macos_metadata(tmp_path)

    assert not (tmp_path / "__MACOSX").exists() and result.files_removed == 2 and not result.kept


def test_a_lower_case_ds_store_goes(tmp_path):
    """Two in one library, Finder's state inside like any other."""
    _file(tmp_path / "Supported/.ds_store", finder_state())

    result = strip_macos_metadata(tmp_path)

    assert not (tmp_path / "Supported/.ds_store").exists() and result.files_removed == 1


def test_a_ds_store_that_is_not_finder_state_is_kept(tmp_path):
    _file(tmp_path / ".DS_Store", b"my notes, named oddly")

    result = strip_macos_metadata(tmp_path)

    assert (tmp_path / ".DS_Store").exists() and result.kept == (".DS_Store",)


def test_an_icloud_placeholder_goes_and_a_file_merely_named_like_one_stays(tmp_path):
    from tests.unit.mac_files import placeholder

    _file(tmp_path / "Unsupported/.ClonePassanger6P1.stl.icloud", placeholder("ClonePassanger6P1.stl"))
    _file(tmp_path / "Unsupported/.Helmet.stl.icloud", b"solid Helmet")

    result = strip_macos_metadata(tmp_path)

    assert not (tmp_path / "Unsupported/.ClonePassanger6P1.stl.icloud").exists()
    assert result.kept == ("Unsupported/.Helmet.stl.icloud",)


def test_an_empty_folder_icon_goes_and_a_folder_named_icon_is_never_looked_at(tmp_path):
    """An `Icon_` can be a folder of models: a Mac's `Icon` file renamed
    for Windows, or named so by its maker."""
    _file(tmp_path / "Set/Icon\r", b"")
    _file(tmp_path / "Other/Icon\r", b"not empty")
    _file(tmp_path / "230_Icon Supported/Icon_/Icon_Supported.stl", b"solid icon")

    result = strip_macos_metadata(tmp_path)

    assert not (tmp_path / "Set").exists()
    assert result.kept == ("Other/Icon\r",)
    assert (tmp_path / "230_Icon Supported/Icon_/Icon_Supported.stl").exists()


def test_real_files_whose_names_start_with_a_dot_are_never_looked_at(tmp_path):
    """Beside one library's junk, real files a looser rule would take: a
    caliber's leading dot, and models hidden by a dot."""
    names = [".25 B&K - 180g KLM.SLDPRT", ".Birdcage bottoml.stl", ".new_cobra_gnome.stl", ".~lock.Shopping list.ods#"]
    for name in names:
        _file(tmp_path / name, b"real")

    result = strip_macos_metadata(tmp_path)

    assert all((tmp_path / name).exists() for name in names)
    assert result.empty and not result.kept


def test_a_link_named_like_metadata_is_kept_and_never_followed(tmp_path):
    target = _file(tmp_path / "elsewhere/.DS_Store", finder_state())
    (tmp_path / "pack").mkdir()
    (tmp_path / "pack/.DS_Store").symlink_to(target)

    result = strip_macos_metadata(tmp_path / "pack")

    assert (tmp_path / "pack/.DS_Store").is_symlink() and target.exists()
    assert result.kept == (".DS_Store",)


def test_a_file_still_open_elsewhere_in_a_macosx_folder_is_left_to_go_by_itself(tmp_path):
    """Never chased, and its folder stays."""
    _file(tmp_path / "__MACOSX/._a.stl", fork())
    _file(tmp_path / "__MACOSX/.fuse_hidden0000000a00000001", fork())

    result = strip_macos_metadata(tmp_path)

    assert (tmp_path / "__MACOSX/.fuse_hidden0000000a00000001").exists()
    assert result.files_removed == 1 and not result.kept


def test_a_second_copy_of_a_leftover_on_another_disk_goes_too(tmp_path, monkeypatch):
    """The share shows the next disk's copy once the first is gone -
    opened, as the first was."""
    from tests.unit.test_share_copies import SecondDisk

    disk = SecondDisk(monkeypatch)
    ds_store = _file(tmp_path / "pack/.DS_Store", finder_state())
    disk.hold(ds_store)
    disk.hold(ds_store, data=b"a different file now")

    result = strip_macos_metadata(tmp_path / "pack")

    assert ds_store.read_bytes() == b"a different file now"
    assert result.files_removed == 1


def test_the_name_rule_covers_the_new_kinds_and_nothing_near_them():
    for name in (".ds_store", "Icon\r", ".Clone.stl.icloud"):
        assert is_macos_metadata_name(name), name
    for name in ("Icon", "Icon_", "Clone.stl.icloud", ".icloud", "DS_Store.txt"):
        assert not is_macos_metadata_name(name), repr(name)
