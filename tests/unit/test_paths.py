import pytest

from omnichest3d.paths import ensure_within


def test_a_child_is_allowed(tmp_path):
    root = tmp_path / "stl_tmp"
    child = root / "cool pack"
    assert ensure_within(child, root, action="remove", root_label="stl_tmp root") == child


def test_a_deep_descendant_is_allowed(tmp_path):
    root = tmp_path / "stl_out"
    deep = root / "_UNSORTED" / "cool pack" / "parts"
    assert ensure_within(deep, root, action="remove", root_label="stl_out root") == deep


def test_the_root_itself_is_refused(tmp_path):
    # The empty-name case: `root / ""` is `root`. is_relative_to() alone
    # would pass this, which is why ensure_within exists.
    root = tmp_path / "stl_tmp"
    root.mkdir()
    with pytest.raises(RuntimeError, match="not contained under stl_tmp root"):
        ensure_within(root / "", root, action="remove", root_label="stl_tmp root")


def test_a_parent_escape_is_refused(tmp_path):
    # The ".." case: `root / ".."` resolves to the directory holding every
    # share, not to anything inside the root.
    root = tmp_path / "stl_tmp"
    root.mkdir()
    with pytest.raises(RuntimeError, match="not contained under stl_tmp root"):
        ensure_within(root / "..", root, action="remove", root_label="stl_tmp root")


def test_an_unrelated_path_is_refused(tmp_path):
    root = tmp_path / "stl_tmp"
    with pytest.raises(RuntimeError, match="not contained under stl_tmp root"):
        ensure_within(tmp_path / "somewhere else", root, action="remove", root_label="stl_tmp root")


def test_a_symlink_pointing_outside_the_root_is_refused(tmp_path):
    root = tmp_path / "stl_tmp"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    link = root / "escape"
    link.symlink_to(outside)
    with pytest.raises(RuntimeError, match="not contained under stl_tmp root"):
        ensure_within(link, root, action="remove", root_label="stl_tmp root")


def test_the_action_and_root_label_appear_in_the_message(tmp_path):
    root = tmp_path / "stl_dl"
    with pytest.raises(RuntimeError, match=r"refusing to delete .* not contained under stl_dl root"):
        ensure_within(tmp_path / "elsewhere.zip", root, action="delete", root_label="stl_dl root")
