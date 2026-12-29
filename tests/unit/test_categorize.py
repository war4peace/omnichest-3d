import logging
import shutil
import tempfile
from pathlib import Path

import pytest

from omnichest3d import copying
from omnichest3d.execution import library_moves, reconcile
from omnichest3d.execution.categorize import PlaceTaken, categorize_into_stl_out, staging_path


def _categorize(stl_tmp_dest, stl_out_dest, *, stl_tmp_root, stl_out_root) -> list[tuple]:
    """What the run's journal is told, in order: the staged folder's name,
    and that the pack has its place, with whether stl_tmp still holds it."""
    told = []
    categorize_into_stl_out(
        stl_tmp_dest,
        stl_out_dest,
        stl_tmp_root=stl_tmp_root,
        stl_out_root=stl_out_root,
        config_path=stl_tmp_root.parent / "config",
        staging=lambda staged: told.append(("staging", staged.name)),
        landed=lambda: told.append(("landed", stl_out_dest.name, stl_tmp_dest.exists())),
    )
    return told


def test_same_filesystem_uses_a_plain_rename(tmp_path):
    src = tmp_path / "stl_tmp" / "pack"
    src.mkdir(parents=True)
    (src / "model.stl").write_bytes(b"x")
    dest = tmp_path / "stl_out" / "_UNSORTED" / "pack"

    told = _categorize(
        src, dest, stl_tmp_root=tmp_path / "stl_tmp", stl_out_root=tmp_path / "stl_out"
    )

    assert (dest / "model.stl").read_bytes() == b"x"
    assert not src.exists()
    assert told == [("landed", "pack", False)]


def test_cross_device_fallback_copies_then_cleans_up(tmp_path, monkeypatch):
    src = tmp_path / "stl_tmp" / "pack"
    src.mkdir(parents=True)
    (src / "model.stl").write_bytes(b"x")
    dest = tmp_path / "stl_out" / "_UNSORTED" / "pack"

    def fake_rename(self, target):
        raise OSError("simulated EXDEV: cross-device link")

    monkeypatch.setattr("pathlib.Path.rename", fake_rename)

    told = _categorize(
        src, dest, stl_tmp_root=tmp_path / "stl_tmp", stl_out_root=tmp_path / "stl_out"
    )

    assert (dest / "model.stl").read_bytes() == b"x"
    assert not src.exists()
    # Told before what is left in stl_tmp goes, which takes as long as it
    # takes: the tidy-up of a run cut off there knows of the pack.
    assert told == [("staging", ".pack.partial"), ("landed", "pack", True)]


def test_source_cleanup_uses_ignore_errors(tmp_path, monkeypatch):
    # Real bug found running against real downloads: stl_tmp and stl_out
    # are separate NFS shares, so the fallback path is copytree+rmtree.
    # An NFS/FUSE "silly rename" artifact (.fuse_hidden*) can regenerate
    # under the source directory and make a *strict* rmtree of the
    # now-redundant source fail with "Directory not empty" even though
    # the copy fully succeeded - shutil.move's own internal rmtree call
    # has no ignore_errors, so that failure propagated as a hard error,
    # wrongly marking a fully-succeeded categorization as failed. The
    # fix is to run the copy (correctness-critical) and the source
    # cleanup (best-effort) as separate steps, with ignore_errors=True
    # on the cleanup - this test confirms that contract by spying on the
    # actual shutil.rmtree call.
    src = tmp_path / "stl_tmp" / "pack"
    src.mkdir(parents=True)
    (src / "model.stl").write_bytes(b"x")
    dest = tmp_path / "stl_out" / "_UNSORTED" / "pack"

    monkeypatch.setattr("pathlib.Path.rename", lambda self, target: (_ for _ in ()).throw(OSError("EXDEV")))

    calls = []
    real_rmtree = shutil.rmtree

    def spy_rmtree(path, *args, **kwargs):
        calls.append(kwargs)
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr("omnichest3d.execution.categorize.shutil.rmtree", spy_rmtree)

    _categorize(
        src, dest, stl_tmp_root=tmp_path / "stl_tmp", stl_out_root=tmp_path / "stl_out"
    )

    assert (dest / "model.stl").read_bytes() == b"x"
    assert calls == [{"ignore_errors": True}]


def test_retries_cleanup_once_if_first_attempt_leaves_a_leftover(tmp_path, monkeypatch):
    # Real bug found and fixed: the .fuse_hidden* artifact (see above)
    # cascades - one deep, transient rmdir failure makes every ancestor
    # directory fail its own rmdir too, even though every real file was
    # actually removed. Confirmed against real downloads: a full run
    # left 1037 empty leftover directories in stl_tmp - the complete
    # path structure of nearly every unit, zero files - because nothing
    # ever retried.
    #
    # The artifact can survive past 400 s, and the tool's own copies
    # make none, so the retry is a safety net rather than the mechanism.
    # The shape below is exactly what a leftover from an interrupted
    # previous run looks like, which is what the retry still covers. The
    # first rmtree call leaves an empty directory behind (as the real
    # artifact does once every file is gone), the second actually
    # removes it.
    src = tmp_path / "stl_tmp" / "pack"
    src.mkdir(parents=True)
    (src / "model.stl").write_bytes(b"x")
    dest = tmp_path / "stl_out" / "_UNSORTED" / "pack"

    monkeypatch.setattr("pathlib.Path.rename", lambda self, target: (_ for _ in ()).throw(OSError("EXDEV")))

    real_rmtree = shutil.rmtree
    calls = []

    def flaky_rmtree(path, *args, **kwargs):
        calls.append(path)
        if len(calls) == 1:
            real_rmtree(path, ignore_errors=True)
            Path(path).mkdir()  # simulate the artifact: dir left behind, now genuinely empty
            return
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr("omnichest3d.execution.categorize.shutil.rmtree", flaky_rmtree)

    _categorize(
        src, dest, stl_tmp_root=tmp_path / "stl_tmp", stl_out_root=tmp_path / "stl_out"
    )

    assert (dest / "model.stl").read_bytes() == b"x"
    assert not src.exists()  # the retry actually finished the job
    assert len(calls) == 2


def test_refuses_a_source_that_is_the_stl_tmp_root(tmp_path):
    # The second line of defense: pointed at the stl_tmp root this would
    # move the ENTIRE scratch share into the library and then rmtree it.
    stl_tmp = tmp_path / "stl_tmp"
    stl_tmp.mkdir()
    (stl_tmp / "someone elses pack").mkdir()
    dest = tmp_path / "stl_out" / "_UNSORTED" / "pack"

    with pytest.raises(RuntimeError, match="not contained under stl_tmp root"):
        _categorize(
            stl_tmp, dest, stl_tmp_root=stl_tmp, stl_out_root=tmp_path / "stl_out"
        )

    assert (stl_tmp / "someone elses pack").is_dir()
    assert not dest.exists()


def test_refuses_a_destination_that_is_the_stl_out_root(tmp_path):
    stl_tmp = tmp_path / "stl_tmp"
    src = stl_tmp / "pack"
    src.mkdir(parents=True)
    (src / "model.stl").write_bytes(b"x")
    stl_out = tmp_path / "stl_out"
    stl_out.mkdir()

    with pytest.raises(RuntimeError, match="not contained under its library"):
        _categorize(src, stl_out, stl_tmp_root=stl_tmp, stl_out_root=stl_out)

    assert (src / "model.stl").read_bytes() == b"x"


def test_refuses_a_destination_that_escapes_the_stl_out_root(tmp_path):
    stl_tmp = tmp_path / "stl_tmp"
    src = stl_tmp / "pack"
    src.mkdir(parents=True)
    stl_out = tmp_path / "stl_out"
    stl_out.mkdir()

    with pytest.raises(RuntimeError, match="not contained under its library"):
        _categorize(
            src, stl_out / "_UNSORTED" / "..", stl_tmp_root=stl_tmp, stl_out_root=stl_out
        )


def test_the_cross_device_copy_goes_through_the_copy_helper(tmp_path, monkeypatch):
    # This is the site every accepted unit's bytes flow through, and
    # shutil.copytree would issue copy_file_range - which over NFSv4.2
    # leaves the source undeletable for minutes, so the rmtree below
    # could not be final no matter how it was written.
    src = tmp_path / "stl_tmp" / "pack"
    src.mkdir(parents=True)
    (src / "model.stl").write_bytes(b"x")
    dest = tmp_path / "stl_out" / "_UNSORTED" / "pack"

    monkeypatch.setattr("pathlib.Path.rename", lambda self, target: (_ for _ in ()).throw(OSError("EXDEV")))

    seen = []
    real_copy_tree = copying.copy_tree

    def spy(source, destination):
        seen.append((Path(source).name, Path(destination).name))
        return real_copy_tree(source, destination)

    monkeypatch.setattr("omnichest3d.execution.categorize.copy_tree", spy)

    _categorize(
        src, dest, stl_tmp_root=tmp_path / "stl_tmp", stl_out_root=tmp_path / "stl_out"
    )

    assert seen == [("pack", ".pack.partial")]
    assert (dest / "model.stl").read_bytes() == b"x"
    assert not src.exists()


def test_a_source_surviving_both_cleanup_attempts_is_logged_not_raised(tmp_path, monkeypatch, caplog):
    # The copy is the correctness-critical half and it succeeded, so
    # raising here would mark a good unit FAILED while its content sat
    # in stl_out. But a delete that did not happen must not be silent
    # either.
    src = tmp_path / "stl_tmp" / "pack"
    src.mkdir(parents=True)
    (src / "model.stl").write_bytes(b"x")
    dest = tmp_path / "stl_out" / "_UNSORTED" / "pack"

    monkeypatch.setattr("pathlib.Path.rename", lambda self, target: (_ for _ in ()).throw(OSError("EXDEV")))
    monkeypatch.setattr(
        "omnichest3d.execution.categorize.shutil.rmtree", lambda path, *a, **kw: None
    )

    with caplog.at_level(logging.WARNING, logger="omnichest3d.execution.categorize"):
        _categorize(
            src, dest, stl_tmp_root=tmp_path / "stl_tmp", stl_out_root=tmp_path / "stl_out"
        )

    assert (dest / "model.stl").read_bytes() == b"x"  # the copy still succeeded
    assert "could not remove the source" in caplog.text
    assert str(src) in caplog.text


# --- The copy stages, then renames ---


def _fail_on(name: str, real_copy_file):
    """A copy_file that refuses one file by name, the way ENOSPC or a
    dropped mount refuses one part-way through a real tree."""

    def _copy(src, dst):
        if Path(src).name == name:
            raise OSError(28, "No space left on device")
        return real_copy_file(src, dst)

    return _copy


def test_a_copy_that_fails_part_way_leaves_nothing_in_stl_out(tmp_path, monkeypatch):
    # copy_tree continues past a file it could not copy and raises the
    # collected list at the end, so without staging this would leave
    # four of five files sitting at the real pack name - no row, no
    # cover, and reconcile would adopt it as a complete pack on its next
    # pass.
    src = tmp_path / "stl_tmp" / "unit"
    src.mkdir(parents=True)
    for i in range(5):
        (src / f"m{i}.stl").write_bytes(b"x" * 10)
    stl_out = tmp_path / "stl_out"
    dest = stl_out / "_UNSORTED" / "unit"

    monkeypatch.setattr("pathlib.Path.rename", lambda self, target: (_ for _ in ()).throw(OSError("EXDEV")))
    monkeypatch.setattr(
        "omnichest3d.copying.copy_file", _fail_on("m2.stl", copying.copy_file)
    )

    with pytest.raises(shutil.Error):
        _categorize(
            src, dest, stl_tmp_root=tmp_path / "stl_tmp", stl_out_root=stl_out
        )

    assert list((stl_out / "_UNSORTED").iterdir()) == []  # neither the pack nor the staged copy
    assert sorted(p.name for p in src.iterdir()) == [f"m{i}.stl" for i in range(5)]


def test_the_copy_is_staged_under_a_name_reconcile_skips(tmp_path, monkeypatch):
    # The staged folder is visible in stl_out for as long as the copy
    # takes - minutes, for a real 6 GB pack - so what protects the
    # library during that window is the name itself.
    src = tmp_path / "stl_tmp" / "pack"
    src.mkdir(parents=True)
    (src / "model.stl").write_bytes(b"x")
    stl_out = tmp_path / "stl_out"
    dest = stl_out / "_UNSORTED" / "pack"

    monkeypatch.setattr("pathlib.Path.rename", lambda self, target: (_ for _ in ()).throw(OSError("EXDEV")))

    seen: list[Path] = []
    real_copy_tree = copying.copy_tree

    def spy(source, destination):
        result = real_copy_tree(source, destination)
        seen.append(Path(destination))
        return result

    monkeypatch.setattr("omnichest3d.execution.categorize.copy_tree", spy)

    _categorize(src, dest, stl_tmp_root=tmp_path / "stl_tmp", stl_out_root=stl_out)

    assert seen == [stl_out / "_UNSORTED" / ".pack.partial"]
    assert _reconcile_verdict_on(".pack.partial") == "dot-prefixed"
    assert (dest / "model.stl").read_bytes() == b"x"
    assert not seen[0].exists()


def _reconcile_verdict_on(name: str) -> str | None:
    """reconcile's own answer for a folder of this name, asked of a real
    directory so the is_dir() check inside it passes."""
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / name
        folder.mkdir()
        return reconcile._is_skippable(folder)


def test_a_staged_folder_left_by_an_interrupted_run_is_reclaimed(tmp_path, monkeypatch, caplog):
    # A killed process leaves the staged copy behind, and copy_tree will
    # not write into a directory that exists - so without this the same
    # unit would fail on every future run. Safe to remove and nothing
    # else: only this function creates that name, it is never a pack,
    # and what it holds is a prefix of what is about to be copied again.
    src = tmp_path / "stl_tmp" / "pack"
    src.mkdir(parents=True)
    (src / "model.stl").write_bytes(b"new")
    stl_out = tmp_path / "stl_out"
    dest = stl_out / "_UNSORTED" / "pack"
    stale = stl_out / "_UNSORTED" / ".pack.partial"
    stale.mkdir(parents=True)
    (stale / "half.stl").write_bytes(b"old")

    monkeypatch.setattr("pathlib.Path.rename", lambda self, target: (_ for _ in ()).throw(OSError("EXDEV")))

    with caplog.at_level(logging.WARNING, logger="omnichest3d.execution.categorize"):
        _categorize(src, dest, stl_tmp_root=tmp_path / "stl_tmp", stl_out_root=stl_out)

    assert sorted(p.name for p in dest.iterdir()) == ["model.stl"]
    assert not stale.exists()
    assert "interrupted run" in caplog.text


def test_a_destination_that_already_exists_is_refused(tmp_path):
    # The runner checks this before extracting and skips the unit; this
    # is the second line of defence.
    src = tmp_path / "stl_tmp" / "pack"
    src.mkdir(parents=True)
    (src / "model.stl").write_bytes(b"x")
    stl_out = tmp_path / "stl_out"
    dest = stl_out / "_UNSORTED" / "pack"
    dest.mkdir(parents=True)
    (dest / "someone elses model.stl").write_bytes(b"y")

    with pytest.raises(PlaceTaken, match="it already exists"):
        _categorize(src, dest, stl_tmp_root=tmp_path / "stl_tmp", stl_out_root=stl_out)

    assert (dest / "someone elses model.stl").read_bytes() == b"y"
    assert (src / "model.stl").read_bytes() == b"x"


def _two_shares(tmp_path, monkeypatch, *, after_copy):
    """A pack in stl_tmp, its place in the library, and a copy between
    them that `after_copy` follows."""
    src = tmp_path / "stl_tmp" / "pack"
    src.mkdir(parents=True)
    (src / "model.stl").write_bytes(b"x")
    dest = tmp_path / "stl_out" / "_UNSORTED" / "pack"
    real = copying.copy_tree

    def copy_tree(*args, **kwargs):
        real(*args, **kwargs)
        after_copy(dest)

    monkeypatch.setattr("pathlib.Path.rename", lambda self, target: (_ for _ in ()).throw(OSError("EXDEV")))
    monkeypatch.setattr("omnichest3d.execution.categorize.copy_tree", copy_tree)
    return src, dest


def _somebody_s(dest):
    dest.mkdir()
    (dest / "someone elses model.stl").write_bytes(b"y")


def test_a_folder_made_there_while_the_pack_is_copied_is_left_as_it_is(tmp_path, monkeypatch):
    """The copy takes minutes. The clean-up removed whatever was at the
    pack's place, since nothing was there when it began."""
    src, dest = _two_shares(tmp_path, monkeypatch, after_copy=_somebody_s)

    with pytest.raises(PlaceTaken):
        _categorize(src, dest, stl_tmp_root=tmp_path / "stl_tmp", stl_out_root=tmp_path / "stl_out")

    assert [(f.name, f.read_bytes()) for f in dest.iterdir()] == [("someone elses model.stl", b"y")]
    assert list(dest.parent.iterdir()) == [dest]  # The staged copy is gone.
    assert (src / "model.stl").read_bytes() == b"x"


def test_a_copy_that_fails_leaves_a_folder_made_there_too(tmp_path, monkeypatch):
    def fail(dest):
        _somebody_s(dest)
        raise shutil.Error("No space left on device")

    src, dest = _two_shares(tmp_path, monkeypatch, after_copy=fail)

    # What went wrong is the copy's own failure, and is said as that.
    with pytest.raises(shutil.Error, match="No space left"):
        _categorize(src, dest, stl_tmp_root=tmp_path / "stl_tmp", stl_out_root=tmp_path / "stl_out")

    assert (dest / "someone elses model.stl").read_bytes() == b"y"
    assert list(dest.parent.iterdir()) == [dest]


def test_a_pack_that_has_its_place_when_something_fails_is_taken_back(tmp_path, monkeypatch):
    src, dest = _two_shares(tmp_path, monkeypatch, after_copy=lambda _dest: None)
    real = library_moves.move

    def move(*args):
        real(*args)
        raise OSError("the record of it could not be removed")

    monkeypatch.setattr(library_moves, "move", move)

    with pytest.raises(OSError, match="the record of it"):
        _categorize(src, dest, stl_tmp_root=tmp_path / "stl_tmp", stl_out_root=tmp_path / "stl_out")

    assert list(dest.parent.iterdir()) == []
    assert (src / "model.stl").read_bytes() == b"x"


def test_a_staged_name_stays_within_the_component_cap(tmp_path):
    # Nine bytes longer than the pack's own name, against a 255-byte
    # cap - so a name near the cap is trimmed rather than making the
    # copy fail with ENAMETOOLONG.
    name = "z" * library_moves.MAX_COMPONENT_BYTES
    staged = staging_path(tmp_path / "_UNSORTED" / name)

    assert len(staged.name.encode("utf-8")) == library_moves.MAX_COMPONENT_BYTES
    assert staged.name.startswith(".") and staged.name.endswith(".partial")
    assert staged.parent == tmp_path / "_UNSORTED"
