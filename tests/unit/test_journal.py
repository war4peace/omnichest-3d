
import pytest

from omnichest3d.execution.journal import JournalWriter, read_journal


def test_append_and_read_roundtrip(tmp_path):
    with JournalWriter(tmp_path, "run-1") as journal:
        journal.append("unit-a", "Pack A", "mkdir", None, tmp_path / "PackA")
        journal.append("unit-a", "Pack A", "extract", tmp_path / "src.zip", tmp_path / "PackA")

    entries = read_journal(tmp_path, "run-1")
    assert len(entries) == 2
    assert entries[0]["op"] == "mkdir"
    assert entries[0]["source"] is None
    assert entries[1]["op"] == "extract"
    assert entries[1]["source"] == str(tmp_path / "src.zip")
    assert all(e["run_id"] == "run-1" for e in entries)
    assert all("timestamp" in e for e in entries)


def test_read_missing_journal_returns_empty_list(tmp_path):
    assert read_journal(tmp_path, "no-such-run") == []


def test_move_op_accepted(tmp_path):
    with JournalWriter(tmp_path, "run-1") as journal:
        journal.append("unit-a", "Pack A", "move", tmp_path / "stl_tmp" / "PackA", tmp_path / "stl_out" / "PackA")

    entries = read_journal(tmp_path, "run-1")
    assert entries[0]["op"] == "move"


def test_delete_op_accepted_with_no_destination(tmp_path):
    # A source deletion has no destination - it is not reversible and is
    # never replayed backwards. execution/cut_off_run.py reads it purely as the
    # marker that a unit is past its point of no return.
    with JournalWriter(tmp_path, "run-1") as journal:
        journal.append("unit-a", "Pack A", "delete", tmp_path / "stl_dl" / "PackA.zip", None)

    entries = read_journal(tmp_path, "run-1")
    assert entries[0]["op"] == "delete"
    assert entries[0]["source"] == str(tmp_path / "stl_dl" / "PackA.zip")
    assert entries[0]["destination"] is None


def test_unknown_op_rejected(tmp_path):
    with JournalWriter(tmp_path, "run-1") as journal:
        with pytest.raises(ValueError):
            journal.append("unit-a", "Pack A", "bogus_op", None, None)


def test_separate_runs_isolated_in_separate_files(tmp_path):
    with JournalWriter(tmp_path, "run-1") as j1:
        j1.append("u", "U", "mkdir", None, tmp_path / "x")
    with JournalWriter(tmp_path, "run-2") as j2:
        j2.append("u", "U", "mkdir", None, tmp_path / "y")

    assert len(read_journal(tmp_path, "run-1")) == 1
    assert len(read_journal(tmp_path, "run-2")) == 1
