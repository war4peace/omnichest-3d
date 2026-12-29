from omnichest3d.planning.collision import check_stl_out_collision


def test_no_stl_out_collision_when_destination_absent(tmp_path):
    result = check_stl_out_collision(tmp_path / "does-not-exist")
    assert result.checked
    assert not result.collides


def test_stl_out_collision_when_destination_exists(tmp_path):
    dest = tmp_path / "already-here"
    dest.mkdir()
    result = check_stl_out_collision(dest)
    assert result.checked
    assert result.collides


def test_an_empty_folder_in_the_library_is_a_collision_and_stays(tmp_path):
    """The check only reads: an empty folder in the library can be one a
    person made on purpose."""
    dest = tmp_path / "placeholder"
    dest.mkdir()

    assert check_stl_out_collision(dest).collides
    assert dest.is_dir()
