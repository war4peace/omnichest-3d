"""Reading what each printer says it ran (execution/print_runs.py).

architecture.md, "Reading a history". The histories below are invented,
but every case is one the two real printers actually produced: job ids
that start at 000000 on both, a job with no end, a status only the older
machine uses, a 350 mm vase started on a 180 mm printer, and a file that
reached the archive the day after it was printed.
"""

import json

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution.print_runs import (
    SNAPSHOT_FIELDS,
    describe_result,
    import_print_runs,
    link_print_runs,
    read_printer_history,
)
from omnichest3d.rendering.print_job_metadata import PrintJobMetadata

ARCHIVE = "/archive/Prints/FDM"

#: Moonraker's own metadata block, trimmed - including the two kinds of
#: thing a snapshot must NOT keep.
METADATA = {
    "slicer": "PrusaSlicer",
    "slicer_version": "2.9.6",
    "estimated_time": 3269,
    "filament_total": 12810.64,
    "filament_type": "PETG",
    "nozzle_diameter": 0.6,
    "layer_height": 0.3,
    "object_height": 62.1,
    "thumbnails": [{"relative_path": ".thumbs/x-400x300.png"}],
    "gcode_start_byte": 48678,
}


def _config(tmp_path) -> Config:
    for d in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / d).mkdir(exist_ok=True)
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


def _conn(config):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    return conn


def _printer(conn, name, url, *, status=library_db.IN_USE):
    printer_id = library_db.add_printer(conn, name, "fdm")
    library_db.set_printer_moonraker(conn, printer_id, url=url)
    library_db.set_printer_status(conn, printer_id, status)
    return printer_id


def _archive(conn, relative_path, *, profile=None):
    """A print-archive file, as the archive scan would have stored it."""
    return library_db.upsert_print_job(
        conn,
        path=f"{ARCHIVE}/{relative_path}",
        size_bytes=1,
        modified_at="2026-09-01T00:00:00+00:00",
        metadata=PrintJobMetadata(printer_profile=profile),
    )


def _job(job_id, filename, start=1_780_000_000.0, *, status="completed", end=None, **extra):
    job = {
        "job_id": job_id,
        "filename": filename,
        "status": status,
        "start_time": start,
        "end_time": start + 3000 if end is None and status == "completed" else end,
        "print_duration": 2900.0,
        "filament_used": 12834.2,
        "metadata": dict(METADATA),
    }
    job.update(extra)
    return job


def _runs(conn, printer_id=None):
    sql = "SELECT * FROM print_runs" + (" WHERE printer_id = ?" if printer_id else "") + " ORDER BY started_at"
    return [dict(row) for row in conn.execute(sql, (printer_id,) if printer_id else ())]


# --- linking a run to its file ----------------------------------------


def test_a_run_links_to_the_archive_file_whose_path_ends_with_its_own(tmp_path, fake_moonraker):
    """Moonraker says `Vases/rose.gcode`; the archive holds
    `.../Prints/FDM/Vases/rose.gcode`. The configured root is `Prints` and
    the files are under `FDM/`, so a relative-path comparison would never
    match - the suffix is what the two sides share."""
    config = _config(tmp_path)
    conn = _conn(config)
    printer = fake_moonraker()
    _printer(conn, "V-Core", printer.url)
    job_id = _archive(conn, "Vases/rose.gcode")
    printer.jobs = [_job("0001D8", "Vases/rose.gcode")]

    result = import_print_runs(config)

    assert (result.by_path, result.by_name) == (1, 0)
    (run,) = _runs(conn)
    assert run["print_job_id"] == job_id
    assert run["link_state"] == library_db.UNIQUE_LINK


def test_a_file_filed_somewhere_else_is_found_by_its_name(tmp_path, fake_moonraker):
    """The printer kept it under `Maria/`, the archive under `Vases/` -
    the Varga vase was found exactly this way."""
    config = _config(tmp_path)
    conn = _conn(config)
    printer = fake_moonraker()
    _printer(conn, "V-Minion", printer.url)
    job_id = _archive(conn, "Vases/tall_vase.gcode")
    printer.jobs = [_job("000007", "Maria/tall_vase.gcode")]

    result = import_print_runs(config)

    assert (result.by_path, result.by_name) == (0, 1)
    assert _runs(conn)[0]["print_job_id"] == job_id


def test_a_name_held_twice_links_to_neither_unless_the_folder_decides(tmp_path, fake_moonraker):
    """A run on the wrong file would be confidently, invisibly wrong. But
    a folder that matches one of the two is not a guess."""
    config = _config(tmp_path)
    conn = _conn(config)
    printer = fake_moonraker()
    _printer(conn, "V-Core", printer.url)
    in_hardware = _archive(conn, "Hardware/holder.gcode")
    _archive(conn, "Old/holder.gcode")
    printer.jobs = [
        _job("000001", "Hardware/holder.gcode", start=1_780_000_000.0),
        _job("000002", "Jobs/holder.gcode", start=1_780_000_100.0),
    ]

    result = import_print_runs(config)

    decided, undecided = _runs(conn)
    assert decided["print_job_id"] == in_hardware
    assert (undecided["print_job_id"], undecided["link_state"]) == (None, "ambiguous")
    assert result.ambiguous_paths == {"Jobs/holder.gcode": 2}


def test_matching_is_exact_case(tmp_path, fake_moonraker):
    """Unlike print_links.py's object names: these are paths one person
    uploaded to one case-sensitive share, and folding case gained no link
    at all on either real printer."""
    config = _config(tmp_path)
    conn = _conn(config)
    printer = fake_moonraker()
    _printer(conn, "V-Core", printer.url)
    _archive(conn, "Test Prints/cube.gcode")
    printer.jobs = [_job("000001", "TEST PRINTS/Cube.gcode")]

    import_print_runs(config)

    assert _runs(conn)[0]["link_state"] == library_db.UNMATCHED_LINK


def test_a_run_of_a_file_the_archive_never_held_is_kept(tmp_path, fake_moonraker):
    """Three of one printer's runs are calibration prints nobody archives,
    and 164 of another's predate what the archive reaches back to.
    They happened; they stay."""
    config = _config(tmp_path)
    conn = _conn(config)
    printer = fake_moonraker()
    _printer(conn, "V-Core", printer.url)
    printer.jobs = [_job("000001", "TEST PRINTS/Benchy.gcode")]

    result = import_print_runs(config)

    (run,) = _runs(conn)
    assert (run["print_job_id"], run["link_state"]) == (None, library_db.UNMATCHED_LINK)
    assert json.loads(run["metadata_json"])["slicer"] == "PrusaSlicer"
    assert result.unmatched == 1


# --- what a run records -----------------------------------------------


def test_every_run_keeps_a_snapshot_of_the_print_and_nothing_else(tmp_path, fake_moonraker):
    """Linked runs too (architecture.md, "Print runs"): a run can
    lose its file later, and the snapshot is what is left. Not the
    thumbnail list - paths on a Pi that may be gone - nor byte offsets."""
    config = _config(tmp_path)
    conn = _conn(config)
    printer = fake_moonraker()
    _printer(conn, "V-Core", printer.url)
    _archive(conn, "Vases/rose.gcode")
    printer.jobs = [_job("000001", "Vases/rose.gcode")]

    import_print_runs(config)

    (run,) = _runs(conn)
    snapshot = json.loads(run["metadata_json"])
    assert run["link_state"] == library_db.UNIQUE_LINK
    assert snapshot["object_height"] == 62.1
    assert set(snapshot) <= set(SNAPSHOT_FIELDS)
    assert "thumbnails" not in snapshot and "gcode_start_byte" not in snapshot


def test_a_job_id_means_nothing_without_its_printer(tmp_path, fake_moonraker):
    """Both real printers number their jobs from 000000."""
    config = _config(tmp_path)
    conn = _conn(config)
    core, minion = fake_moonraker(), fake_moonraker()
    core_id = _printer(conn, "V-Core", core.url)
    minion_id = _printer(conn, "V-Minion", minion.url)
    core.jobs = [_job("000000", "a.gcode", start=1_713_025_846.0)]
    minion.jobs = [_job("000000", "b.gcode", start=1_680_000_000.0)]

    import_print_runs(config)

    assert [run["remote_path"] for run in _runs(conn, core_id)] == ["a.gcode"]
    assert [run["remote_path"] for run in _runs(conn, minion_id)] == ["b.gcode"]


def test_a_job_id_reused_after_a_history_reset_is_a_new_run_not_an_overwrite(tmp_path, fake_moonraker):
    """The id is a counter Moonraker owns. A two-column key would let a
    reset history overwrite years of runs, one at a time, silently."""
    config = _config(tmp_path)
    conn = _conn(config)
    printer = fake_moonraker()
    _printer(conn, "V-Core", printer.url)
    printer.jobs = [_job("000000", "old.gcode", start=1_713_025_846.0)]
    import_print_runs(config)

    printer.jobs = [_job("000000", "new.gcode", start=1_790_000_000.0)]
    import_print_runs(config)

    assert [run["remote_path"] for run in _runs(conn)] == ["old.gcode", "new.gcode"]


def test_a_print_that_was_running_is_updated_when_it_has_finished(tmp_path, fake_moonraker):
    """The case `since` would have got wrong: it is exclusive, so the job
    running at the last import would never have been fetched again."""
    config = _config(tmp_path)
    conn = _conn(config)
    printer = fake_moonraker()
    _printer(conn, "V-Core", printer.url)
    printer.jobs = [_job("0001D9", "long.gcode", status="in_progress", end=None)]
    import_print_runs(config)

    printer.jobs = [_job("0001D9", "long.gcode", status="completed", end=1_780_090_000.0)]
    result = import_print_runs(config)

    (run,) = _runs(conn)
    assert (run["status"], run["ended_at"]) == ("completed", "2026-05-29T21:26:40+00:00")
    assert (result.printers[0].new, result.printers[0].changed) == (0, 1)


def test_a_run_with_no_end_and_a_status_one_printer_invented_is_stored(tmp_path, fake_moonraker):
    """Three of the 1,138 real runs have no end_time, and `in_progress` is
    a value only one of the two produces - which is why `status` has no
    CHECK."""
    config = _config(tmp_path)
    conn = _conn(config)
    printer = fake_moonraker()
    _printer(conn, "V-Minion", printer.url)
    printer.jobs = [_job("0001AA", "flower.gcode", status="in_progress", end=None, print_duration=0.0)]

    import_print_runs(config)

    (run,) = _runs(conn)
    assert (run["status"], run["ended_at"], run["print_seconds"]) == ("in_progress", None, 0.0)


def test_an_unchanged_history_writes_nothing_the_second_time(tmp_path, fake_moonraker):
    config = _config(tmp_path)
    conn = _conn(config)
    printer = fake_moonraker()
    _printer(conn, "V-Core", printer.url)
    _archive(conn, "Vases/rose.gcode")
    printer.jobs = [_job("000001", "Vases/rose.gcode"), _job("000002", "gone.gcode", start=1_780_000_500.0)]
    import_print_runs(config)
    before = _runs(conn)

    result = import_print_runs(config)

    assert _runs(conn) == before
    assert (result.printers[0].read, result.printers[0].new, result.printers[0].changed) == (2, 0, 0)


def test_a_job_missing_what_identifies_it_is_skipped_not_fatal(tmp_path, fake_moonraker):
    config = _config(tmp_path)
    conn = _conn(config)
    printer = fake_moonraker()
    _printer(conn, "V-Core", printer.url)
    broken = _job("000001", "x.gcode")
    broken["start_time"] = None
    printer.jobs = [broken, _job("000002", "fine.gcode", start=1_780_000_900.0)]

    result = import_print_runs(config)

    assert [run["remote_path"] for run in _runs(conn)] == ["fine.gcode"]
    assert result.printers[0].skipped == 1


# --- what an import must never do -------------------------------------


def test_a_job_sliced_for_another_machine_links_and_leaves_printer_id_alone(tmp_path, fake_moonraker):
    """The Varga vase: sliced for someone else's 400 mm machine, started on
    the 180 mm V-Minion, cancelled at 42 s. Both facts are true, so the
    run links - and print_jobs.printer_id, which could hold only one of
    them, is not written."""
    config = _config(tmp_path)
    conn = _conn(config)
    printer = fake_moonraker()
    _printer(conn, "V-Minion", printer.url)
    job_id = _archive(conn, "Vases/Elegant_Vase_350mm.gcode", profile="RatRig V-Core-3-400 - Varga")
    printer.jobs = [_job("000007", "Maria/Elegant_Vase_350mm.gcode", status="cancelled", end=1_780_000_042.0)]

    import_print_runs(config)

    assert _runs(conn)[0]["print_job_id"] == job_id
    assert library_db.get_print_job(conn, job_id)["printer_id"] is None


def test_printed_status_is_never_written(tmp_path, fake_moonraker):
    """`completed` means the file reached its last line, not that the part
    came out. Nothing here touches models at all."""
    config = _config(tmp_path)
    conn = _conn(config)
    printer = fake_moonraker()
    _printer(conn, "V-Core", printer.url)
    _archive(conn, "Vases/rose.gcode")
    printer.jobs = [_job("000001", "Vases/rose.gcode")]
    before = conn.execute("SELECT COUNT(*) FROM models WHERE printed_status != 'none'").fetchone()[0]

    import_print_runs(config)

    assert conn.execute("SELECT COUNT(*) FROM models WHERE printed_status != 'none'").fetchone()[0] == before


# --- the archive moving underneath the runs ---------------------------


def test_a_file_that_reaches_the_archive_after_its_run_links_next_time(tmp_path, fake_moonraker):
    """A printer's newest job was printed after the last archive scan.
    Linking reads the database, so the next import finds it - without the
    printer having to say anything new."""
    config = _config(tmp_path)
    conn = _conn(config)
    printer = fake_moonraker()
    _printer(conn, "V-Core", printer.url)
    printer.jobs = [_job("0001D8", "Jobs/gilet.gcode")]
    import_print_runs(config)
    assert _runs(conn)[0]["link_state"] == library_db.UNMATCHED_LINK

    job_id = _archive(conn, "Jobs/gilet.gcode")
    import_print_runs(config)

    assert _runs(conn)[0]["print_job_id"] == job_id


def test_linking_alone_counts_the_runs_that_found_a_file_and_asks_no_printer(tmp_path, fake_moonraker):
    """What the print archive's scan ends with."""
    config = _config(tmp_path)
    conn = _conn(config)
    printer = fake_moonraker()
    _printer(conn, "V-Core", printer.url)
    _archive(conn, "Jobs/rose.gcode")
    printer.jobs = [
        _job("1", "Jobs/gilet.gcode", 1.0), _job("2", "Jobs/gilet.gcode", 2.0), _job("3", "Jobs/rose.gcode", 3.0)
    ]
    import_print_runs(config)
    job_id = _archive(conn, "Jobs/gilet.gcode")
    printer.requests.clear()

    assert (link_print_runs(config), link_print_runs(config)) == (2, 0)

    assert [run["print_job_id"] for run in _runs(conn)].count(job_id) == 2
    assert printer.requests == []


def test_a_run_whose_file_leaves_the_archive_goes_unmatched_and_keeps_its_snapshot(tmp_path, fake_moonraker):
    """The trigger, not a rule every deleting call site must remember -
    print_job_objects_unlinked's argument, applied to runs."""
    config = _config(tmp_path)
    conn = _conn(config)
    printer = fake_moonraker()
    _printer(conn, "V-Core", printer.url)
    _archive(conn, "Vases/rose.gcode")
    printer.jobs = [_job("000001", "Vases/rose.gcode")]
    import_print_runs(config)

    library_db.delete_print_jobs_outside(conn, [], [ARCHIVE])

    (run,) = _runs(conn)
    assert (run["print_job_id"], run["link_state"]) == (None, library_db.UNMATCHED_LINK)
    assert json.loads(run["metadata_json"])["filament_type"] == "PETG"


def test_a_person_s_answer_is_never_relinked(tmp_path, fake_moonraker):
    config = _config(tmp_path)
    conn = _conn(config)
    printer = fake_moonraker()
    _printer(conn, "V-Core", printer.url)
    printer.jobs = [_job("000001", "Vases/rose.gcode")]
    import_print_runs(config)
    with conn:
        conn.execute("UPDATE print_runs SET confirmed_at = '2026-09-11T00:00:00+00:00'")

    _archive(conn, "Vases/rose.gcode")
    import_print_runs(config)

    (run,) = _runs(conn)
    assert (run["print_job_id"], run["link_state"]) == (None, library_db.UNMATCHED_LINK)


# --- printers that cannot or must not be asked ------------------------


def test_a_printer_that_is_off_is_reported_and_the_other_is_still_imported(tmp_path, fake_moonraker):
    """A printer that is off is a normal answer."""
    config = _config(tmp_path)
    conn = _conn(config)
    core = fake_moonraker()
    _printer(conn, "V-Core", core.url)
    _printer(conn, "V-Minion", "http://127.0.0.1:9")
    core.jobs = [_job("000001", "a.gcode")]

    result = import_print_runs(config)

    by_name = {outcome.name: outcome for outcome in result.printers}
    assert by_name["V-Minion"].unreachable
    assert by_name["V-Core"].new == 1
    assert "V-Minion: not reachable" in "\n".join(describe_result(result))


def test_a_retired_printer_is_not_contacted_but_its_runs_still_relink(tmp_path, fake_moonraker):
    """Retiring keeps a printer's runs and stops asking it. Linking reads the database, so its runs still
    follow the archive."""
    config = _config(tmp_path)
    conn = _conn(config)
    printer = fake_moonraker()
    printer_id = _printer(conn, "Sold", printer.url)
    printer.jobs = [_job("000001", "Vases/rose.gcode")]
    import_print_runs(config)
    asked = len(printer.requests)

    library_db.set_printer_status(conn, printer_id, library_db.RETIRED)
    job_id = _archive(conn, "Vases/rose.gcode")
    import_print_runs(config)
    assert _runs(conn)[0]["print_job_id"] == job_id

    assert len(printer.requests) == asked


def test_a_printer_without_the_history_component_is_not_asked_for_history(tmp_path, fake_moonraker):
    """Capability is detected from `components`, never from a version
    string - RatOS ships its own selection."""
    config = _config(tmp_path)
    conn = _conn(config)
    printer = fake_moonraker()
    printer.components = ["file_manager", "machine"]
    _printer(conn, "Bare", printer.url)

    result = import_print_runs(config)

    assert "history component" in result.printers[0].error
    assert printer.paths_requested == [("GET", "/server/info")]


def test_a_printer_that_answered_is_marked_seen_and_one_that_did_not_is_not(tmp_path, fake_moonraker):
    config = _config(tmp_path)
    conn = _conn(config)
    printer = fake_moonraker()
    seen = _printer(conn, "V-Core", printer.url)
    unseen = _printer(conn, "V-Minion", "http://127.0.0.1:9")

    import_print_runs(config)

    assert library_db.get_printer(conn, seen)["last_seen_at"] is not None
    assert library_db.get_printer(conn, unseen)["last_seen_at"] is None


# --- one printer, as the server reads it ------------------------------


def test_one_printers_history_is_read_and_its_runs_alone_are_linked(tmp_path, fake_moonraker):
    config = _config(tmp_path)
    conn = _conn(config)
    core, minion = fake_moonraker(), fake_moonraker()
    core_id, minion_id = _printer(conn, "V-Core", core.url), _printer(conn, "V-Minion", minion.url)
    core.jobs = minion.jobs = [_job("000001", "Jobs/gilet.gcode")]
    import_print_runs(config)
    job_id = _archive(conn, "Jobs/gilet.gcode")
    core.jobs = [*core.jobs, _job("000002", "Jobs/gilet.gcode", 1_780_100_000.0)]
    minion.requests.clear()

    outcome = read_printer_history(config, core_id)

    assert (outcome.read, outcome.new, outcome.changed, outcome.trouble) == (2, 1, 0, "")
    assert [run["print_job_id"] for run in _runs(conn, core_id)] == [job_id, job_id]
    assert [run["print_job_id"] for run in _runs(conn, minion_id)] == [None] and minion.requests == []
    assert library_db.get_printer(conn, core_id)["last_seen_at"] is not None


def test_a_printer_that_is_no_longer_read_is_not_asked(tmp_path, fake_moonraker):
    """Deleted, retired or left without an address after it was decided to
    read it, and before its turn came."""
    config = _config(tmp_path)
    conn = _conn(config)
    printer = fake_moonraker()
    sold = _printer(conn, "Sold", printer.url, status=library_db.RETIRED)
    bare = _printer(conn, "Bare", None)

    assert [read_printer_history(config, n) for n in (sold, bare, 999)] == [None, None, None]
    assert printer.requests == []


# --- the summary ------------------------------------------------------


def test_with_no_printer_to_ask_the_summary_says_so(tmp_path):
    config = _config(tmp_path)

    lines = describe_result(import_print_runs(config))

    assert lines[0].startswith("No printer in use has a Moonraker address")


def test_the_summary_counts_what_linked_and_how(tmp_path, fake_moonraker):
    config = _config(tmp_path)
    conn = _conn(config)
    printer = fake_moonraker()
    _printer(conn, "V-Core", printer.url)
    _archive(conn, "Vases/rose.gcode")
    printer.jobs = [
        _job("000001", "Vases/rose.gcode", start=1_780_000_000.0),
        _job("000002", "Vases/rose.gcode", start=1_780_010_000.0),
        _job("000003", "TEST PRINTS/cube.gcode", start=1_780_020_000.0),
    ]

    lines = describe_result(import_print_runs(config))

    assert lines[0] == "V-Core: 3 runs read, 3 new, 0 updated."
    assert lines[1] == "Linked 2 of 3 runs to 1 print-archive file (2 by path, 0 by name)."
    assert lines[2].startswith("1 ran a file the print archive does not hold")


# --- the join, as one function ----------------------------------------


def _rows(*paths):
    return [{"id": n, "path": path} for n, path in enumerate(paths, start=1)]


def test_the_matcher_prefers_the_folder_then_the_name_and_refuses_to_guess():
    """match_print_job is the one definition of the join: the import links
    every run through it, and the Printers page resolves the file on the
    bed through it, so the two cannot disagree."""
    from omnichest3d.execution.print_runs import index_print_jobs, match_print_job

    index = index_print_jobs(
        _rows(f"{ARCHIVE}/Hardware/holder.gcode", f"{ARCHIVE}/Old/holder.gcode", f"{ARCHIVE}/Vases/rose.gcode")
    )

    by_path = match_print_job("Hardware/holder.gcode", index)
    by_name = match_print_job("Maria/rose.gcode", index)
    ambiguous = match_print_job("Jobs/holder.gcode", index)
    missing = match_print_job("TEST PRINTS/cube.gcode", index)

    assert (by_path.print_job_id, by_path.how) == (1, "path")
    assert (by_name.print_job_id, by_name.how) == (3, "name")
    assert (ambiguous.print_job_id, ambiguous.link_state, ambiguous.candidates) == (None, "ambiguous", 2)
    assert (missing.print_job_id, missing.link_state) == (None, library_db.UNMATCHED_LINK)
