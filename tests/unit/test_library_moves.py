"""library_moves.refuse_bad_component, the one check every name a person
types for a folder goes through: a pack's name (renaming it, the renames
list, the pre-check), a category, a pack set, a merge.

Its older rules are tested through each caller; this holds the Windows
half.
"""

import errno
import json
import os
import shutil
from pathlib import Path

import pytest

from omnichest3d import library_db, library_folders, library_permissions
from omnichest3d.config import Config
from omnichest3d.execution import library_moves
from omnichest3d.execution.library_moves import MoveRefused, refuse_bad_component


@pytest.mark.parametrize(
    ("typed", "said"),
    [
        ("Warhammer 40k: Orks", "cannot contain “:”"),
        ('Cat"><img src=x onerror=alert(1)>', "cannot contain “\"” or “<” or “>”"),
        ("Why?", "cannot contain “?”"),
        ("Best*Of", "cannot contain “*”"),
        ("Either|Or", "cannot contain “|”"),
        ("Back\\slash", "cannot contain “\\”"),
        ("Tab\there", "cannot contain a control character"),
        ("Two\tcontrol\ncharacters", "cannot contain a control character. A"),
        ("CON", "“CON” is a name Windows keeps for a device"),
        ("con.stl", "“con.stl” is a name Windows keeps for a device"),
        ("Lpt9", "“Lpt9” is a name Windows keeps for a device"),
        ("NUL.tar.gz", "“NUL.tar.gz” is a name Windows keeps for a device"),
        ("Ends with a dot.", "cannot end in a dot"),
    ],
)
def test_a_component_a_windows_client_cannot_open_is_refused(typed, said):
    """The library is browsed from Windows and the helper opens a model by
    a Windows path; Samba shows such a name mangled, which neither can
    match. The sentence says why."""
    with pytest.raises(MoveRefused, match="[Aa] Windows computer could not open it") as refused:
        refuse_bad_component(typed, what="pack name")
    assert said in str(refused.value)


@pytest.mark.parametrize(
    "typed",
    [
        "Warhammer 40k - Orks",
        "Tim & Jenny's #1 (v2) [fixed]",
        "Café 50% off, 3+ figures!",
        "Console",
        "COM10",
        "Concrete Lp",
        "Warhammer 40k： Orks",  # a full-width colon is an ordinary letter to Windows
    ],
)
def test_a_name_windows_can_open_is_kept(typed):
    assert refuse_bad_component(typed, what="pack name") == typed


def test_edge_spaces_are_taken_off_rather_than_refused():
    """Windows drops a trailing space as it drops a trailing dot; a typed
    one is taken off, as it always was, so it never reaches the disk."""
    assert refuse_bad_component("  Orks  ", what="category name") == "Orks"


# --- a file copied into a pack ---


def test_a_file_copied_in_is_under_its_hidden_name_until_it_is_whole(tmp_path):
    source, target = tmp_path / "wing.stl", tmp_path / "pack" / "wing.stl"
    source.write_bytes(b"wing")
    source.chmod(0o600)
    target.parent.mkdir()
    told = []

    def making(hidden):
        told.append(hidden)
        assert list(target.parent.iterdir()) == []

    library_moves.copy_in(source, target, making=making)

    assert target.read_bytes() == b"wing" and source.exists()
    assert target.stat().st_mode & 0o777 == library_permissions.FILE_MODE
    assert [hidden.parent for hidden in told] == [target.parent]
    assert told[0].name.startswith(library_moves.COPYING_PREFIX)
    assert list(target.parent.iterdir()) == [target]


def test_a_file_that_took_the_name_while_it_copied_is_left_alone(tmp_path):
    source, target = tmp_path / "wing.stl", tmp_path / "pack" / "wing.stl"
    source.write_bytes(b"wing")
    target.parent.mkdir()

    with pytest.raises(FileExistsError):
        library_moves.copy_in(source, target, making=lambda hidden: target.write_bytes(b"someone else's"))

    assert target.read_bytes() == b"someone else's"
    assert list(target.parent.iterdir()) == [target]


# --- what the next start makes of a copy cut short ---


@pytest.fixture
def library(tmp_path):
    """A library with a hidden copy in a pack, as a stop left it, written
    down by a server that is gone."""
    config = Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=0.0,
        free_space_safety_margin=1.15,
    )
    pack = config.stl_out_path / "Lamps" / "Sun"
    pack.mkdir(parents=True)
    (pack / "sun.stl").write_bytes(b"sun")
    conn = library_db.connect(config.database_path)
    library_db.initialize_schema(conn)
    library_folders.sync(conn, config)
    hidden = pack / ".omnichest-moving-0123"
    with library_moves.in_hand(config.config_path, pack / "wing.stl") as making:
        hidden.write_bytes(b"wi")
        making(hidden)
    (record,) = (config.config_path / library_moves.IN_HAND).iterdir()
    assert record.exists()
    yield conn, config, hidden, record
    conn.close()


def test_a_hidden_copy_goes_and_its_pack_is_left_as_it_was(library):
    conn, config, hidden, record = library

    assert len(library_moves.settle(conn, config.config_path)) == 1

    assert [f.name for f in hidden.parent.iterdir()] == ["sun.stl"]
    assert not record.exists()


def test_a_library_that_is_not_there_is_asked_again_at_the_next_start(library, tmp_path):
    conn, config, hidden, record = library
    config.stl_out_path.rename(tmp_path / "away")

    assert library_moves.settle(conn, config.config_path) == []
    assert record.exists()

    (tmp_path / "away").rename(config.stl_out_path)
    assert len(library_moves.settle(conn, config.config_path)) == 1
    assert not hidden.exists()


def test_a_copy_another_process_of_the_tool_is_making_is_left_to_it(library, monkeypatch):
    conn, config, hidden, record = library
    entry = json.loads(record.read_text())
    record.write_text(json.dumps({**entry, "pid": entry["pid"] + 1}))
    monkeypatch.setattr(
        library_moves.records, "an_omnichest3d_process", lambda pid, started=None: pid == entry["pid"] + 1
    )

    assert library_moves.settle(conn, config.config_path) == []
    assert hidden.exists() and record.exists()


def test_a_place_in_no_library_is_left_alone(library, tmp_path):
    conn, config, _hidden, record = library
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_bytes(b"mine")
    entry = json.loads(record.read_text())
    record.write_text(json.dumps({**entry, "hidden": str(elsewhere), "to": str(tmp_path / "there")}))

    assert library_moves.settle(conn, config.config_path) == []
    assert elsewhere.exists() and not record.exists()


def test_a_record_that_is_not_its_own_is_ignored(library):
    conn, config, hidden, record = library
    for text in ("not json", "[]", "{}", "3"):
        record.write_text(text)
        assert library_moves.settle(conn, config.config_path) == []
    assert hidden.exists()


def test_a_move_that_fails_leaves_nothing_written_down(tmp_path, monkeypatch):
    source, target = tmp_path / "Lamps" / "Sun", tmp_path / "Lights" / "Sun"
    source.mkdir(parents=True)
    (source / "sun.stl").write_bytes(b"sun")
    target.parent.mkdir()
    real = os.rename

    def rename(old, new, *args, **kwargs):
        if Path(old) == source:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real(old, new, *args, **kwargs)

    def full(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "rename", rename)
    with monkeypatch.context() as patched:
        patched.setattr(library_moves.copying, "copy_file", full)
        with pytest.raises((OSError, shutil.Error)):
            library_moves.move(source, target, tmp_path / "config")
    assert (source / "sun.stl").exists() and list(target.parent.iterdir()) == []
    assert list((tmp_path / "config" / library_moves.IN_HAND).iterdir()) == []

    library_moves.move(source, target, tmp_path / "config")

    assert (target / "sun.stl").read_bytes() == b"sun" and not source.exists()
    assert list((tmp_path / "config" / library_moves.IN_HAND).iterdir()) == []
