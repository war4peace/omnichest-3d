"""A retired printer's prints given to another, and its history read again
(library_db/prints.py): no print is ever in two places, and each knows who
printed it."""

from __future__ import annotations

import sqlite3

import pytest

from omnichest3d import library_db
from omnichest3d.library_db import PickedRuns


@pytest.fixture
def conn(tmp_path):
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)
    yield conn
    conn.close()


def _run(n: int, status="completed", job=None) -> library_db.PrintRun:
    return library_db.PrintRun(
        job or f"{n:06X}", f"2026-09-{n:02d}T10:00:00+00:00", f"Vases/{n}.gcode", status, None, 60.0, None, None
    )


def _printer(conn, name, *runs, retired=False) -> int:
    printer_id = library_db.add_printer(conn, name, "fdm")
    library_db.write_print_runs(conn, printer_id, runs)
    if retired:
        library_db.set_printer_status(conn, printer_id, library_db.RETIRED)
    return printer_id


def _assign(conn, printer_id, to, *ids, shown=None):
    picked = PickedRuns(printer_id, ids=ids or None)
    return library_db.assign_print_runs(conn, picked, to, shown=shown or library_db.count_picked_runs(conn, picked))


def _has(conn, printer_id) -> list[tuple[str, str, str | None]]:
    """What a printer has, oldest first: the file, its outcome, and who
    printed it when that is another."""
    return [
        (run["remote_path"], run["status"], run["printed_on"])
        for run in reversed(library_db.list_printer_runs(conn, PickedRuns(printer_id), 100))
    ]


def test_a_history_read_again_brings_back_the_deleted_and_no_second_copy_of_the_assigned(conn):
    old = _printer(conn, "Old", _run(1), _run(2), _run(3), retired=True)
    new = _printer(conn, "New")
    third, second, _first = library_db.list_printer_runs(conn, PickedRuns(old), 9)
    assert _assign(conn, old, new, second["id"]) == 1
    assert library_db.delete_print_runs(conn, PickedRuns(old, ids=(third["id"],)), shown=1)
    assert _has(conn, old) == [("Vases/1.gcode", "completed", None)]

    library_db.write_print_runs(conn, old, [_run(1), _run(2, "cancelled"), _run(3), _run(4)])

    assert _has(conn, old) == [(f"Vases/{n}.gcode", "completed", None) for n in (1, 3, 4)]
    # The one given away is refreshed where it is: it ended after all.
    assert _has(conn, new) == [("Vases/2.gcode", "cancelled", "Old")]


def test_the_reading_counts_an_assigned_print_as_known(conn):
    old = _printer(conn, "Old", _run(1), _run(2), retired=True)
    _assign(conn, old, _printer(conn, "New"))

    assert len(library_db.print_run_facts(conn, old)) == 2
    assert library_db.count_runs_assigned_away(conn, old) == 2


def test_a_print_given_on_keeps_its_first_printer_and_given_back_is_its_own_again(conn):
    old, middle = _printer(conn, "Old", _run(1), retired=True), _printer(conn, "Middle", _run(2), retired=True)
    last = _printer(conn, "Last", retired=True)

    assert (_assign(conn, old, middle), _assign(conn, middle, last)) == (1, 2)
    assert _has(conn, last) == [("Vases/1.gcode", "completed", "Old"), ("Vases/2.gcode", "completed", "Middle")]

    assert _assign(conn, last, old) == 2
    assert _has(conn, old) == [("Vases/1.gcode", "completed", None), ("Vases/2.gcode", "completed", "Middle")]
    library_db.write_print_runs(conn, old, [_run(1)])
    library_db.write_print_runs(conn, middle, [_run(2)])
    assert (len(_has(conn, old)), _has(conn, middle)) == (2, [])


def test_one_machine_listed_twice_never_has_a_print_twice(conn):
    """Its prints stay where the other has them, and those given to it are
    the ones its own history then names."""
    old, again = _printer(conn, "Old", _run(1), _run(2), retired=True), _printer(conn, "Again", _run(1))

    assert _assign(conn, old, again) == 1
    library_db.write_print_runs(conn, again, [_run(1), _run(2), _run(3)])

    assert [file for file, _, _ in _has(conn, again)] == ["Vases/1.gcode", "Vases/2.gcode", "Vases/3.gcode"]
    assert _has(conn, old) == [("Vases/1.gcode", "completed", None)]
    # Two printers that number their jobs alike are no such thing.
    other = _printer(conn, "Other", _run(9, job="000001"))
    assert _assign(conn, old, other) == 1


def test_only_what_was_shown_of_a_retired_printer_is_touched(conn):
    old, new = _printer(conn, "Old", _run(1), _run(2)), _printer(conn, "New", _run(3))
    all_of_it = PickedRuns(old)

    # In use, then not as many as shown.
    assert not library_db.delete_print_runs(conn, all_of_it, shown=2)
    assert library_db.assign_print_runs(conn, all_of_it, new, shown=2) is None
    library_db.set_printer_status(conn, old, library_db.RETIRED)
    assert not library_db.delete_print_runs(conn, all_of_it, shown=1)
    assert library_db.assign_print_runs(conn, all_of_it, new, shown=3) is None
    theirs = library_db.list_printer_runs(conn, PickedRuns(new), 9)[0]["id"]
    assert library_db.delete_print_runs(conn, PickedRuns(old, ids=(theirs,)), shown=0)

    assert (len(_has(conn, old)), len(_has(conn, new))) == (2, 1)
    with pytest.raises(sqlite3.IntegrityError):
        library_db.assign_print_runs(conn, all_of_it, 999, shown=2)
    assert len(_has(conn, old)) == 2


def test_a_print_of_a_deleted_printer_keeps_its_name(conn):
    old, new = _printer(conn, "Old", _run(1), retired=True), _printer(conn, "New")
    _assign(conn, old, new)
    library_db.set_printer_name(conn, old, "Older")

    assert library_db.remove_printer(conn, old) == 0
    assert _has(conn, new) == [("Vases/1.gcode", "completed", "Older")]
    # Its number is not given to the next one, which could claim the print.
    assert _printer(conn, "Next") > new


def test_a_database_from_before_gets_the_two_columns(tmp_path):
    """Schema 90, over a print_runs made without them."""
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)
    _printer(conn, "Old", _run(1), _run(2))
    conn.executescript(
        "DROP INDEX idx_print_runs_printed_on; ALTER TABLE print_runs DROP COLUMN printed_on_id; "
        "ALTER TABLE print_runs DROP COLUMN printed_on; PRAGMA user_version = 89;"
    )
    conn.close()

    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 90
    assert [tuple(r) for r in conn.execute("SELECT printed_on_id, printed_on FROM print_runs")] == [(None, None)] * 2
    assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'idx_print_runs_printed_on'").fetchone()
    conn.close()
