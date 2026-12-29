"""Attaching a print job to the model it printed
(execution/print_links.py).

Linking a print to its models (architecture.md, "Linking a print to its models"). Half of
this file is about the answers the pass REFUSES to give, which is the point of it:
`Base.stl` can match a thousand packs, and a print attached to the wrong one would be
confidently, invisibly wrong on a page a user trusts.
"""

import threading

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution.print_links import describe_result, link_print_job_objects
from omnichest3d.rendering.print_job_metadata import PrintJobMetadata, PrintedObject


def _objects_by_link_state(conn) -> dict[str, int]:
    """How many printed objects are in each link state."""
    return dict(conn.execute("SELECT link_state, COUNT(*) FROM print_job_objects GROUP BY link_state").fetchall())


def _config(tmp_path, *roots) -> Config:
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
        print_archive_paths=tuple(roots),
    )


def _conn(config):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    return conn


def _pack(conn, config, name, models):
    dest = config.stl_out_path / "_UNSORTED" / name
    dest.mkdir(parents=True, exist_ok=True)
    with conn:
        pack_id = conn.execute(
            """
            INSERT INTO packs (unit_id, display_name, kind, stl_out_path, source_names,
                               run_id, accepted_at)
            VALUES (?, ?, 'single_archive', ?, '[]', 'run-1', '2026-09-07T00:00:00+00:00')
            """,
            (f"unit-{name}", name, str(dest)),
        ).lastrowid
        for model in models:
            conn.execute(
                "INSERT INTO models (pack_id, relative_path, ext, size_bytes) VALUES (?, ?, 'stl', 1)",
                (pack_id, model),
            )
    return pack_id, dest


def _job(conn, path, *names):
    return library_db.upsert_print_job(
        conn,
        path=str(path),
        size_bytes=1,
        modified_at="2026-09-07T00:00:00+00:00",
        metadata=PrintJobMetadata(objects=tuple(PrintedObject(n, 1) for n in names)),
    )


def _states(conn, job_id):
    return {row["name"]: row for row in library_db.list_print_job_objects(conn, job_id)}


# --- the three answers ------------------------------------------------


def test_a_job_inside_a_pack_belongs_to_that_pack(tmp_path):
    """The strongest signal there is, and since the scan defaults to
    `stl_out` it is the common one: 4,317 of one library's 4,320
    `.gcode` files sit inside a pack."""
    config = _config(tmp_path)
    conn = _conn(config)
    pack_id, folder = _pack(conn, config, "Cool Pack", ["VaseV914.stl"])
    job_id = _job(conn, folder / "printed.gcode", "VaseV914.stl")

    result = link_print_job_objects(config)

    assert (result.by_containment, result.by_name) == (1, 0)
    row = _states(_conn(config), job_id)["VaseV914.stl"]
    assert row["pack_id"] == pack_id
    assert row["link_state"] == "unique"


def test_containment_beats_a_name_that_points_elsewhere(tmp_path):
    """The file is IN the pack. Nothing a name says can be better
    evidence than that, and a name that matches somewhere else is
    exactly how a plausible wrong answer gets in."""
    config = _config(tmp_path)
    conn = _conn(config)
    inside, folder = _pack(conn, config, "The Pack It Is In", ["thing.stl"])
    _pack(conn, config, "A Pack With The Same Name In It", ["thing.stl"])
    job_id = _job(conn, folder / "printed.gcode", "thing.stl")

    link_print_job_objects(config)

    assert _states(_conn(config), job_id)["thing.stl"]["pack_id"] == inside


def test_a_job_in_a_subfolder_of_a_pack_still_belongs_to_it(tmp_path):
    config = _config(tmp_path)
    conn = _conn(config)
    pack_id, folder = _pack(conn, config, "Cool Pack", ["VaseV914.stl"])
    (folder / "gcode" / "0.2mm").mkdir(parents=True)
    job_id = _job(conn, folder / "gcode" / "0.2mm" / "printed.gcode", "VaseV914.stl")

    link_print_job_objects(config)

    assert _states(_conn(config), job_id)["VaseV914.stl"]["pack_id"] == pack_id


def test_a_name_that_matches_exactly_one_pack_is_linked(tmp_path):
    config = _config(tmp_path)
    conn = _conn(config)
    pack_id, _ = _pack(conn, config, "Vases", ["Deep/VaseV914.stl"])
    _pack(conn, config, "Other", ["something-else.stl"])
    job_id = _job(conn, tmp_path / "archive" / "job.gcode", "VaseV914.stl")

    result = link_print_job_objects(config)

    assert (result.by_containment, result.by_name) == (0, 1)
    row = _states(_conn(config), job_id)["VaseV914.stl"]
    assert row["pack_id"] == pack_id
    assert row["link_state"] == "unique"


def test_a_name_in_several_packs_is_linked_to_none_of_them(tmp_path):
    """The rule the whole module exists for. `Base.stl` matches 1,272
    packs in one library; a guess would be wrong 1,271 times out of
    1,272 and would look exactly like the right answer."""
    config = _config(tmp_path)
    conn = _conn(config)
    for name in ("Kit A", "Kit B", "Kit C"):
        _pack(conn, config, name, ["Base.stl"])
    job_id = _job(conn, tmp_path / "archive" / "job.gcode", "Base.stl")

    result = link_print_job_objects(config)

    assert result.ambiguous == 1
    assert result.ambiguous_names == {"Base.stl": 3}
    row = _states(_conn(config), job_id)["Base.stl"]
    assert row["pack_id"] is None
    assert row["link_state"] == "ambiguous"


def test_a_name_in_no_pack_is_recorded_as_the_answer_it_is(tmp_path):
    """Many object names are a user's own CAD and printer parts.
    Unmatched is correct and permanent, not a gap."""
    config = _config(tmp_path)
    conn = _conn(config)
    _pack(conn, config, "Vases", ["VaseV914.stl"])
    job_id = _job(conn, tmp_path / "archive" / "job.gcode", "Aquaero Holder for MoRa_V3.stl")

    result = link_print_job_objects(config)

    assert result.unmatched == 1
    row = _states(_conn(config), job_id)["Aquaero Holder for MoRa_V3.stl"]
    assert row["link_state"] == "unmatched"
    assert row["pack_id"] is None


def test_the_name_match_ignores_case(tmp_path):
    """A slicer records the name the operating system gave it and a
    library records the name the vendor shipped. `Frame.STL` beside
    `frame.stl` is the same file to everyone but a byte comparison."""
    config = _config(tmp_path)
    conn = _conn(config)
    pack_id, _ = _pack(conn, config, "Hardware", ["Frame.STL"])
    job_id = _job(conn, tmp_path / "archive" / "job.gcode", "frame.stl")

    link_print_job_objects(config)

    assert _states(_conn(config), job_id)["frame.stl"]["pack_id"] == pack_id


# --- which model, not just which pack ----------------------------------


def test_a_single_matching_model_in_the_pack_is_named(tmp_path):
    config = _config(tmp_path)
    conn = _conn(config)
    pack_id, _ = _pack(conn, config, "Vases", ["Deep/VaseV914.stl", "other.stl"])
    job_id = _job(conn, tmp_path / "archive" / "job.gcode", "VaseV914.stl")

    link_print_job_objects(config)

    conn = _conn(config)
    row = _states(conn, job_id)["VaseV914.stl"]
    expected = conn.execute(
        "SELECT id FROM models WHERE relative_path = 'Deep/VaseV914.stl'"
    ).fetchone()["id"]
    assert row["model_id"] == expected


def test_the_same_name_twice_in_one_pack_still_links_the_pack(tmp_path):
    """Ordinary: a pack ships `body.stl` in `Presupported/` and again in
    `Unsupported/`. The pack is right and is the useful half; picking one
    of the two models would be a guess."""
    config = _config(tmp_path)
    conn = _conn(config)
    pack_id, _ = _pack(conn, config, "Dragon", ["Presupported/body.stl", "Unsupported/body.stl"])
    job_id = _job(conn, tmp_path / "archive" / "job.gcode", "body.stl")

    link_print_job_objects(config)

    row = _states(_conn(config), job_id)["body.stl"]
    assert row["pack_id"] == pack_id
    assert row["model_id"] is None
    assert row["link_state"] == "unique"


# --- re-running -------------------------------------------------------


def test_a_persons_answer_is_never_overwritten(tmp_path):
    config = _config(tmp_path)
    conn = _conn(config)
    chosen, _ = _pack(conn, config, "The One They Picked", ["Base.stl"])
    _pack(conn, config, "Another With A Base", ["Base.stl"])
    job_id = _job(conn, tmp_path / "archive" / "job.gcode", "Base.stl")
    object_id = library_db.list_print_job_objects(conn, job_id)[0]["id"]
    library_db.set_print_job_object_link(
        conn, object_id, model_id=None, pack_id=chosen, link_state="unique", confirmed=True
    )

    result = link_print_job_objects(config)

    assert result.considered == 0, "an answered object is not even offered to the pass"
    row = _states(_conn(config), job_id)["Base.stl"]
    assert (row["pack_id"], row["link_state"]) == (chosen, "unique")
    assert row["confirmed_at"] is not None


def test_a_pack_arriving_later_answers_a_job_read_long_ago(tmp_path):
    """Why this is re-runnable on its own: the library moves without the
    archive moving, so nothing about the job file would trigger a
    re-read."""
    config = _config(tmp_path)
    conn = _conn(config)
    job_id = _job(conn, tmp_path / "archive" / "job.gcode", "VaseV914.stl")
    assert link_print_job_objects(config).unmatched == 1

    pack_id, _ = _pack(_conn(config), config, "Vases", ["VaseV914.stl"])
    result = link_print_job_objects(config)

    assert result.by_name == 1
    assert _states(_conn(config), job_id)["VaseV914.stl"]["pack_id"] == pack_id


def test_a_derived_link_is_recomputed_when_the_library_changes(tmp_path):
    """`unique` was derived, so a second pack with the same name has to
    turn it back into a question."""
    config = _config(tmp_path)
    conn = _conn(config)
    _pack(conn, config, "Vases", ["VaseV914.stl"])
    job_id = _job(conn, tmp_path / "archive" / "job.gcode", "VaseV914.stl")
    link_print_job_objects(config)
    assert _states(_conn(config), job_id)["VaseV914.stl"]["link_state"] == "unique"

    _pack(_conn(config), config, "Vases Again", ["VaseV914.stl"])
    result = link_print_job_objects(config)

    assert result.ambiguous == 1
    assert _states(_conn(config), job_id)["VaseV914.stl"]["link_state"] == "ambiguous"


def test_running_twice_over_an_unchanged_library_writes_the_same_answers(tmp_path):
    config = _config(tmp_path)
    conn = _conn(config)
    _pack(conn, config, "Vases", ["VaseV914.stl"])
    job_id = _job(conn, tmp_path / "archive" / "job.gcode", "VaseV914.stl")
    link_print_job_objects(config)
    first = dict(_states(_conn(config), job_id)["VaseV914.stl"])

    link_print_job_objects(config)

    assert dict(_states(_conn(config), job_id)["VaseV914.stl"]) == first


def test_nothing_to_link_is_not_an_error(tmp_path):
    config = _config(tmp_path)
    _conn(config)

    result = link_print_job_objects(config)

    assert result.considered == 0
    assert describe_result(result) == ["Nothing new to link."]


def test_a_stopped_pass_keeps_what_it_already_decided(tmp_path):
    config = _config(tmp_path)
    conn = _conn(config)
    _pack(conn, config, "Vases", ["VaseV914.stl"])
    _job(conn, tmp_path / "archive" / "job.gcode", "VaseV914.stl")
    cancel = threading.Event()
    cancel.set()

    result = link_print_job_objects(config, cancel=cancel)

    assert result.linked == 0
    assert _objects_by_link_state(_conn(config)) == {"unmatched": 1}


# --- the summary --------------------------------------------------------


def test_the_summary_names_the_worst_ambiguities(tmp_path):
    """"65 could be several packs" is not actionable; `Base.stl (1272
    packs)` is."""
    config = _config(tmp_path)
    conn = _conn(config)
    for name in ("A", "B", "C"):
        _pack(conn, config, name, ["Base.stl", "Top.stl"])
    _job(conn, tmp_path / "archive" / "job.gcode", "Base.stl", "Top.stl")

    summary = describe_result(link_print_job_objects(config))

    assert any("Base.stl (3 packs)" in line for line in summary)
    assert any("Top.stl (3 packs)" in line for line in summary)


def test_the_summary_separates_the_two_ways_of_linking(tmp_path):
    config = _config(tmp_path)
    conn = _conn(config)
    _, folder = _pack(conn, config, "Cool Pack", ["inside.stl"])
    _pack(conn, config, "Elsewhere", ["byname.stl"])
    _job(conn, folder / "printed.gcode", "inside.stl")
    _job(conn, tmp_path / "archive" / "job.gcode", "byname.stl")

    summary = describe_result(link_print_job_objects(config))

    assert "Linked 2 of 2 plate objects" in summary[0]
    assert "1 by the pack they sit in, 1 by name" in summary[0]
