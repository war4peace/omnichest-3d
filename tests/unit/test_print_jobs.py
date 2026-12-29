"""The print-job store: what was printed, and what in the library it
turned out to be (library_db, schema version 21).

The print archive's store (architecture.md, "The print archive"). Nothing
here reads a `.gcode` - the reader has its own tests in
test_gcode_metadata.py - so every fixture is a `PrintJobMetadata` built
by hand, which is exactly the seam the store was given so it could be
tested with a dict.

The tests that matter most are the three about things going away: a
person's link surviving a re-slice, a deleted pack correcting the state
that pointed at it, and a deleted job taking its picture with it. Each
of those is a rule nothing else enforces.
"""

import sqlite3

import pytest

from omnichest3d import library_db
from omnichest3d.rendering.print_job_metadata import PrintJobMetadata, PrintedObject


def _print_job_count(conn) -> int:
    """How many print jobs the database holds."""
    return conn.execute("SELECT COUNT(*) FROM print_jobs").fetchone()[0]


def _objects_by_link_state(conn) -> dict[str, int]:
    """How many printed objects are in each link state."""
    return dict(conn.execute("SELECT link_state, COUNT(*) FROM print_job_objects GROUP BY link_state").fetchall())


def _print_job_at(conn, path: str):
    """The print job of the file at `path`, or None."""
    return conn.execute("SELECT * FROM print_jobs WHERE path = ?", (path,)).fetchone()


def _conn(tmp_path):
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)
    return conn


def _metadata(**overrides) -> PrintJobMetadata:
    """A full PrusaSlicer read, in the value shapes the real archive has."""
    fields = {
        "slicer": "PrusaSlicer 2.8.1+win64",
        "print_seconds": 13595,
        "filament_mm": 34029.8,
        "material_cm3": 81.85,
        "material_g": 101.5,
        "material_cost": 2.03,
        "printer_profile": "RatRig V-Core-3-500 - 0.6mm Nozzle",
        "printer_model": "VC3_500",
        "nozzle_mm": 0.6,
        "gcode_flavor": "klipper",
        "bed_shape": "0x0,500x0,500x500,0x500",
        "max_print_height_mm": 500.0,
        "print_profile": "0.20mm HF - 0.6mm Nozzle",
        "layer_height_mm": 0.2,
        "first_layer_height_mm": 0.4,
        "infill_percent": 10.0,
        "infill_pattern": "grid",
        "perimeters": 2,
        "supports": False,
        "vase_mode": False,
        "filament_profile": "Generic PETG HF - 0.6mm Nozzle",
        "filament_type": "PETG",
        "filament_vendor": "Generic",
        "filament_colour": "#FF0000",
        "nozzle_temp_c": 230,
        "bed_temp_c": 80,
        "objects": (PrintedObject("VaseV914.stl", 1),),
        "objects_complete": True,
        "settings": {"layer_height": "0.2", "nozzle_diameter": "0.6"},
    }
    fields.update(overrides)
    return PrintJobMetadata(**fields)


def _store(
    conn,
    *,
    path="/prints/FDM/vase.gcode",
    size_bytes=24_636_056,
    modified_at="2024-11-04T08:36:25+00:00",
    **overrides,
):
    return library_db.upsert_print_job(
        conn,
        path=path,
        size_bytes=size_bytes,
        modified_at=modified_at,
        metadata=_metadata(**overrides),
    )


def _pack(conn, tmp_path, name="Vases", models=("VaseV914.stl",)):
    """A real pack row with real model rows, since the link columns are
    foreign keys and the deletion behaviour is what half of this file
    tests."""
    dest = tmp_path / "stl_out" / name
    dest.mkdir(parents=True, exist_ok=True)
    with conn:
        cursor = conn.execute(
            """
            INSERT INTO packs (unit_id, display_name, kind, stl_out_path, source_names,
                               run_id, accepted_at)
            VALUES (?, ?, 'single_archive', ?, '[]', 'run-1', '2026-09-07T00:00:00+00:00')
            """,
            (f"unit-{name}", name, str(dest)),
        )
        pack_id = cursor.lastrowid
        model_ids = [
            conn.execute(
                "INSERT INTO models (pack_id, relative_path, ext, size_bytes) VALUES (?, ?, 'stl', 1)",
                (pack_id, model),
            ).lastrowid
            for model in models
        ]
    return pack_id, model_ids


# --- storing a job ----------------------------------------------------


def test_a_job_is_stored_with_every_field_the_reader_named(tmp_path):
    """The columns are a one-for-one projection of PrintJobMetadata, so a
    field that reaches the reader and stops at the database would be a
    silent loss."""
    conn = _conn(tmp_path)

    job_id = _store(conn)

    row = library_db.get_print_job(conn, job_id)
    assert row["path"] == "/prints/FDM/vase.gcode"
    assert row["slicer"] == "PrusaSlicer 2.8.1+win64"
    assert row["print_seconds"] == 13595
    assert row["material_g"] == 101.5
    assert row["material_cost"] == 2.03
    assert row["printer_profile"] == "RatRig V-Core-3-500 - 0.6mm Nozzle"
    assert row["printer_model"] == "VC3_500"
    assert row["nozzle_mm"] == 0.6
    assert row["layer_height_mm"] == 0.2
    assert row["infill_percent"] == 10.0
    assert row["infill_pattern"] == "grid"
    assert row["perimeters"] == 2
    assert row["supports"] == 0
    assert row["vase_mode"] == 0
    assert row["filament_type"] == "PETG"
    assert row["filament_colour"] == "#FF0000"
    assert row["bed_temp_c"] == 80
    assert row["gcode_flavor"] == "klipper"
    assert row["objects_complete"] == 1


def test_every_metadata_column_is_actually_a_column(tmp_path):
    """The projection is written out by hand in
    `_PRINT_JOB_METADATA_COLUMNS`, so it can drift from both the table
    and the dataclass. This is what notices."""
    conn = _conn(tmp_path)
    table = {row["name"] for row in conn.execute("PRAGMA table_info(print_jobs)")}
    dataclass_fields = set(vars(_metadata()))

    for column in library_db._PRINT_JOB_METADATA_COLUMNS:
        assert column in table, f"{column} is not a print_jobs column"
        assert column in dataclass_fields, f"{column} is not a PrintJobMetadata field"


def test_the_whole_profile_is_recoverable(tmp_path):
    conn = _conn(tmp_path)
    job_id = _store(conn, settings={"travel_speed": "300", "wipe": "0"})

    assert library_db.print_job_settings(conn, job_id) == {"travel_speed": "300", "wipe": "0"}


def test_a_job_with_no_profile_stores_null_rather_than_an_empty_object(tmp_path):
    """3% of the real archive is Cura, which carries no profile this
    reader can use. `{}` and `null` should not both appear in the column
    meaning the same thing."""
    conn = _conn(tmp_path)
    job_id = _store(conn, settings={}, slicer="Cura_SteamEngine 5.7.1")

    assert library_db.get_print_job(conn, job_id)["settings_json"] is None
    assert library_db.print_job_settings(conn, job_id) == {}


def test_the_objects_are_stored_with_their_copies(tmp_path):
    conn = _conn(tmp_path)
    job_id = _store(
        conn,
        objects=(PrintedObject("tree-1-base.stl", 8), PrintedObject("tree-1-top.stl", 1)),
    )

    stored = library_db.list_print_job_objects(conn, job_id)
    assert [(row["name"], row["copies"]) for row in stored] == [
        ("tree-1-base.stl", 8),
        ("tree-1-top.stl", 1),
    ]
    assert {row["link_state"] for row in stored} == {"unmatched"}


def test_objects_come_back_in_plate_order(tmp_path):
    """Not alphabetical: the order the reader saw them is the order they
    appear in the job's own thumbnail, which is what a person comparing
    the two needs."""
    conn = _conn(tmp_path)
    names = ("Zeta.stl", "Alpha.stl", "Mid.stl")
    job_id = _store(conn, objects=tuple(PrintedObject(n, 1) for n in names))

    assert [row["name"] for row in library_db.list_print_job_objects(conn, job_id)] == list(names)


def test_a_job_with_an_incomplete_object_list_says_so(tmp_path):
    conn = _conn(tmp_path)
    job_id = _store(conn, objects_complete=False)

    assert library_db.get_print_job(conn, job_id)["objects_complete"] == 0


# --- re-reading the same file -----------------------------------------


def test_an_unchanged_file_is_recognised_without_being_opened(tmp_path):
    conn = _conn(tmp_path)
    job_id = _store(conn, path="/p/a.gcode", size_bytes=100, modified_at="2024-01-01T00:00:00+00:00")
    library_db.record_print_job_preview(conn, job_id, None)

    assert library_db.print_job_is_current(conn, "/p/a.gcode", 100, "2024-01-01T00:00:00+00:00")
    assert not library_db.print_job_is_current(conn, "/p/a.gcode", 101, "2024-01-01T00:00:00+00:00")
    assert not library_db.print_job_is_current(conn, "/p/a.gcode", 100, "2024-06-01T00:00:00+00:00")
    assert not library_db.print_job_is_current(conn, "/p/other.gcode", 100, "2024-01-01T00:00:00+00:00")


def test_re_reading_a_path_updates_the_row_rather_than_adding_one(tmp_path):
    conn = _conn(tmp_path)
    first = _store(conn, print_seconds=100)
    second = _store(conn, print_seconds=200, material_g=55.0)

    assert first == second
    assert _print_job_count(conn) == 1
    assert library_db.get_print_job(conn, first)["print_seconds"] == 200
    assert library_db.get_print_job(conn, first)["material_g"] == 55.0


def test_a_re_slice_that_drops_an_object_drops_its_row(tmp_path):
    conn = _conn(tmp_path)
    job_id = _store(conn, objects=(PrintedObject("a.stl", 1), PrintedObject("b.stl", 1)))
    _store(conn, objects=(PrintedObject("a.stl", 3),))

    stored = library_db.list_print_job_objects(conn, job_id)
    assert [(row["name"], row["copies"]) for row in stored] == [("a.stl", 3)]


def test_a_confirmed_link_survives_a_re_slice(tmp_path):
    """The rule nothing else enforces. Re-slicing one object of a
    twelve-object plate at a different layer height must not silently
    discard the links a person made on it - and a re-scan is automatic,
    so nobody would be told."""
    conn = _conn(tmp_path)
    pack_id, (model_id,) = _pack(conn, tmp_path)
    job_id = _store(conn, objects=(PrintedObject("VaseV914.stl", 1), PrintedObject("lid.stl", 1)))
    chosen = library_db.list_print_job_objects(conn, job_id)[0]
    library_db.set_print_job_object_link(
        conn, chosen["id"], model_id=model_id, pack_id=pack_id, link_state="unique", confirmed=True
    )

    _store(conn, objects=(PrintedObject("VaseV914.stl", 2), PrintedObject("lid.stl", 1)))

    after = {row["name"]: row for row in library_db.list_print_job_objects(conn, job_id)}
    assert after["VaseV914.stl"]["confirmed_at"] is not None
    assert after["VaseV914.stl"]["pack_id"] == pack_id
    assert after["VaseV914.stl"]["model_id"] == model_id
    assert after["VaseV914.stl"]["copies"] == 2, "the file still gets to restate the facts"
    assert after["lid.stl"]["confirmed_at"] is None


def test_a_derived_link_does_not_survive_a_re_slice(tmp_path):
    """`unique` was derived from a name. If the file changed, the
    derivation has to run again - only a person's answer is kept."""
    conn = _conn(tmp_path)
    pack_id, (model_id,) = _pack(conn, tmp_path)
    job_id = _store(conn)
    derived = library_db.list_print_job_objects(conn, job_id)[0]
    library_db.set_print_job_object_link(conn, derived["id"], model_id=model_id, pack_id=pack_id, link_state="unique")

    _store(conn)

    after = library_db.list_print_job_objects(conn, job_id)[0]
    assert after["link_state"] == "unmatched"
    assert after["pack_id"] is None


# --- linking ----------------------------------------------------------


def test_a_link_state_outside_the_four_is_refused(tmp_path):
    """Four states, and a fifth spelled by accident would be a row no
    query finds and nothing reports."""
    conn = _conn(tmp_path)
    job_id = _store(conn)
    object_id = library_db.list_print_job_objects(conn, job_id)[0]["id"]

    with pytest.raises(sqlite3.IntegrityError):
        library_db.set_print_job_object_link(conn, object_id, model_id=None, pack_id=None, link_state="probably")


def test_the_same_name_cannot_appear_twice_on_one_plate(tmp_path):
    """The reader folds a repeated object into one row with a `copies`
    count, so two rows with one name would mean the store and the reader
    disagree about what a plate is."""
    conn = _conn(tmp_path)
    job_id = _store(conn)

    with pytest.raises(sqlite3.IntegrityError):
        with conn:
            conn.execute(
                "INSERT INTO print_job_objects (print_job_id, name, copies, link_state) "
                "VALUES (?, 'VaseV914.stl', 1, 'unmatched')",
                (job_id,),
            )


def test_the_linking_pass_is_offered_everything_a_person_has_not_answered(tmp_path):
    """Including rows that ARE linked: a `unique` link was derived from a
    name, and a second pack with that name has to turn it back into a
    question. Only `confirmed` is off limits."""
    conn = _conn(tmp_path)
    pack_id, (model_id,) = _pack(conn, tmp_path)
    job_id = _store(
        conn,
        objects=(PrintedObject("VaseV914.stl", 1), PrintedObject("Base.stl", 1), PrintedObject("mine.stl", 1)),
    )
    rows = {row["name"]: row for row in library_db.list_print_job_objects(conn, job_id)}
    library_db.set_print_job_object_link(
        conn,
        rows["VaseV914.stl"]["id"],
        model_id=model_id,
        pack_id=pack_id,
        link_state="unique",
        confirmed=True,
    )
    library_db.set_print_job_object_link(
        conn, rows["Base.stl"]["id"], model_id=None, pack_id=None, link_state="ambiguous"
    )

    pending = library_db.list_relinkable_print_job_objects(conn)

    assert {row["name"] for row in pending} == {"Base.stl", "mine.stl"}
    assert pending[0]["path"] == "/prints/FDM/vase.gcode"


def test_the_link_states_are_countable(tmp_path):
    conn = _conn(tmp_path)
    pack_id, (model_id,) = _pack(conn, tmp_path)
    job_id = _store(conn, objects=(PrintedObject("a.stl", 1), PrintedObject("b.stl", 1)))
    first = library_db.list_print_job_objects(conn, job_id)[0]
    library_db.set_print_job_object_link(conn, first["id"], model_id=model_id, pack_id=pack_id, link_state="unique")

    assert _objects_by_link_state(conn) == {"unique": 1, "unmatched": 1}


# --- things going away ------------------------------------------------


def test_a_deleted_pack_corrects_the_state_that_pointed_at_it(tmp_path):
    """Verified on sqlite 3.46.1 that an `ON DELETE SET NULL` action
    fires an UPDATE trigger, which is what lets this be a rule of the
    schema rather than something every deleting call site has to
    remember. A row saying `confirmed` with nothing behind it would
    render as "linked" and show an empty pack."""
    conn = _conn(tmp_path)
    pack_id, (model_id,) = _pack(conn, tmp_path)
    job_id = _store(conn)
    object_id = library_db.list_print_job_objects(conn, job_id)[0]["id"]
    library_db.set_print_job_object_link(conn, object_id, model_id=model_id, pack_id=pack_id, link_state="confirmed")

    library_db.delete_pack(conn, pack_id)

    orphaned = library_db.list_print_job_objects(conn, job_id)[0]
    assert orphaned["pack_id"] is None
    assert orphaned["model_id"] is None
    assert orphaned["link_state"] == "unmatched"


def test_deleting_a_pack_is_not_blocked_by_a_print_job(tmp_path):
    """The reason the invariant is a trigger and not a CHECK: measured,
    `CHECK ((link_state IN ('unique','confirmed')) = (pack_id IS NOT
    NULL))` makes this raise IntegrityError, so a print archive would
    quietly make packs undeletable."""
    conn = _conn(tmp_path)
    pack_id, (model_id,) = _pack(conn, tmp_path)
    job_id = _store(conn)
    object_id = library_db.list_print_job_objects(conn, job_id)[0]["id"]
    library_db.set_print_job_object_link(conn, object_id, model_id=model_id, pack_id=pack_id, link_state="unique")

    library_db.delete_pack(conn, pack_id)  # must not raise

    assert conn.execute("SELECT COUNT(*) FROM packs").fetchone()[0] == 0
    assert _print_job_count(conn) == 1


def test_a_deleted_model_leaves_the_pack_link_alone(tmp_path):
    """Reconcile's re-sync removes and re-adds `models` rows routinely.
    The pack is still the right answer, so only pack_id drives the
    state."""
    conn = _conn(tmp_path)
    pack_id, (model_id,) = _pack(conn, tmp_path)
    job_id = _store(conn)
    object_id = library_db.list_print_job_objects(conn, job_id)[0]["id"]
    library_db.set_print_job_object_link(conn, object_id, model_id=model_id, pack_id=pack_id, link_state="confirmed")

    with conn:
        conn.execute("DELETE FROM models WHERE id = ?", (model_id,))

    row = library_db.list_print_job_objects(conn, job_id)[0]
    assert row["model_id"] is None
    assert row["pack_id"] == pack_id
    assert row["link_state"] == "confirmed"


def test_a_deleted_job_takes_its_objects_and_its_picture(tmp_path):
    """Deleted as the walk deletes a job it did not find."""
    conn = _conn(tmp_path)
    job_id = _store(conn)
    library_db.record_print_job_preview(conn, job_id, b"png-bytes")

    assert library_db.delete_print_jobs_outside(conn, [], ["/prints"]) == 1

    assert _print_job_count(conn) == 0
    assert conn.execute("SELECT COUNT(*) FROM print_job_objects").fetchone()[0] == 0
    assert library_db.get_print_job_preview(conn, job_id) is None


def test_jobs_the_walk_did_not_find_are_dropped_with_their_pictures(tmp_path):
    conn = _conn(tmp_path)
    kept = _store(conn, path="/p/kept.gcode")
    gone = _store(conn, path="/p/gone.gcode")
    library_db.record_print_job_preview(conn, kept, b"kept")
    library_db.record_print_job_preview(conn, gone, b"gone")

    removed = library_db.delete_print_jobs_outside(conn, ["/p/kept.gcode"], ["/p"])

    assert removed == 1
    assert [row["path"] for row in library_db.list_print_jobs(conn)] == ["/p/kept.gcode"]
    assert library_db.get_print_job_preview(conn, kept) == b"kept"
    assert library_db.get_print_job_preview(conn, gone) is None


def test_a_walk_that_found_everything_removes_nothing(tmp_path):
    conn = _conn(tmp_path)
    _store(conn, path="/p/a.gcode")
    _store(conn, path="/p/b.gcode")

    assert library_db.delete_print_jobs_outside(conn, ["/p/a.gcode", "/p/b.gcode"], ["/p"]) == 0
    assert _print_job_count(conn) == 2


def test_a_job_under_a_root_this_pass_did_not_walk_is_left_alone(tmp_path):
    """Re-pointing the archive must not erase history. Seen for real:
    changing the root removed 527 perfectly good jobs and reported only
    that "their file is gone", which was untrue - and every link a
    person had confirmed on them would have gone with them."""
    conn = _conn(tmp_path)
    _store(conn, path="/old-archive/vase.gcode")
    _store(conn, path="/new-archive/other.gcode")

    removed = library_db.delete_print_jobs_outside(conn, ["/new-archive/other.gcode"], ["/new-archive"])

    assert removed == 0
    assert _print_job_count(conn) == 2


def test_a_root_prefix_does_not_match_a_sibling_that_merely_starts_the_same(tmp_path):
    """`/archive` must not claim `/archive-old`, which is a different
    folder and a very easy one to have."""
    conn = _conn(tmp_path)
    _store(conn, path="/archive-old/vase.gcode")

    removed = library_db.delete_print_jobs_outside(conn, [], ["/archive"])

    assert removed == 0
    assert _print_job_count(conn) == 1


def test_a_deleted_printer_leaves_the_job_and_its_profile_name(tmp_path):
    """The profile name is what the FILE said and stays true whatever
    happens to the printers table; only the resolved link goes."""
    conn = _conn(tmp_path)
    printer_id = library_db.add_printer(conn, "V-Core 3 500", "fdm")
    job_id = _store(conn)
    with conn:
        conn.execute("UPDATE print_jobs SET printer_id = ? WHERE id = ?", (printer_id, job_id))

    library_db.remove_printer(conn, printer_id)

    row = library_db.get_print_job(conn, job_id)
    assert row["printer_id"] is None
    assert row["printer_profile"] == "RatRig V-Core-3-500 - 0.6mm Nozzle"


# --- the picture ------------------------------------------------------


def test_a_preview_round_trips(tmp_path):
    conn = _conn(tmp_path)
    job_id = _store(conn)

    library_db.record_print_job_preview(conn, job_id, b"\x89PNG-ish")

    assert library_db.get_print_job_preview(conn, job_id) == b"\x89PNG-ish"


def test_a_re_slice_replaces_the_picture_rather_than_keeping_the_old_one(tmp_path):
    """The model-thumbnail twin uses INSERT OR IGNORE because a model's
    geometry does not change under a stable id. A job's file does."""
    conn = _conn(tmp_path)
    job_id = _store(conn)
    library_db.record_print_job_preview(conn, job_id, b"first")

    library_db.record_print_job_preview(conn, job_id, b"second")

    assert library_db.get_print_job_preview(conn, job_id) == b"second"


def test_a_job_is_current_only_while_its_picture_is_there(tmp_path):
    """The pictures are in a file of their own, which a library restored
    without them does not have."""
    conn = _conn(tmp_path)
    file = ("/p/a.gcode", 100, "2024-01-01T00:00:00+00:00")
    job_id = _store(conn, path=file[0], size_bytes=file[1], modified_at=file[2])
    assert not library_db.print_job_is_current(conn, *file), "a reading stopped before the picture was kept"

    library_db.record_print_job_preview(conn, job_id, b"picture")
    assert library_db.print_job_is_current(conn, *file)

    with conn:
        conn.execute("UPDATE images.print_job_previews SET generated_at = '2020-01-01T00:00:00+00:00'")
    assert not library_db.print_job_is_current(conn, *file), "another print's picture"

    with conn:
        conn.execute("DELETE FROM images.print_job_previews")
    assert not library_db.print_job_is_current(conn, *file)


def test_a_re_slice_with_no_picture_does_not_keep_the_old_one(tmp_path):
    conn = _conn(tmp_path)
    job_id = _store(conn)
    library_db.record_print_job_preview(conn, job_id, b"first")

    library_db.record_print_job_preview(conn, job_id, None)

    assert library_db.get_print_job_preview(conn, job_id) is None


def test_a_preview_does_not_collide_with_a_model_thumbnail_of_the_same_id(tmp_path):
    """Different id spaces in the same attached file. Sharing
    `images.thumbnails` would have them overwrite each other, and the
    ids start at 1 in both."""
    conn = _conn(tmp_path)
    _pack(conn, tmp_path)
    model_id = conn.execute("SELECT id FROM models").fetchone()["id"]
    job_id = _store(conn)
    assert job_id == model_id, "the collision this guards against needs equal ids"

    library_db.record_thumbnail(conn, model_id, b"model-thumbnail")
    library_db.record_print_job_preview(conn, job_id, b"job-preview")

    assert library_db.get_thumbnail_data(conn, model_id) == b"model-thumbnail"
    assert library_db.get_print_job_preview(conn, job_id) == b"job-preview"


# --- the schema itself -------------------------------------------------


def test_the_new_tables_arrive_on_an_existing_database(tmp_path):
    """Schema 21 is a pure addition - three tables, one trigger, four
    indexes - so a database stuck below it only has to replay the
    script."""
    conn = _conn(tmp_path)
    conn.execute("PRAGMA user_version = 20")
    conn.executescript("DROP TABLE print_job_objects; DROP TABLE print_jobs; DROP TABLE images.print_job_previews;")

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION
    assert _store(conn)
    assert _print_job_count(conn) == 1


def test_the_preview_store_is_rebuilt_even_at_the_current_version(tmp_path):
    """`thumbnails.db` is regenerable and deleting it is a supported
    thing to do, so the attached tables are created on every connection
    rather than only on a version bump - the same rule the model
    thumbnails already rely on."""
    conn = _conn(tmp_path)
    conn.executescript("DROP TABLE images.print_job_previews;")

    library_db.initialize_schema(conn)  # already at _SCHEMA_VERSION

    job_id = _store(conn)
    library_db.record_print_job_preview(conn, job_id, b"rebuilt")
    assert library_db.get_print_job_preview(conn, job_id) == b"rebuilt"


# --- schema 22: a person's answer is its own axis ----------------------


def test_a_person_can_answer_none_of_these(tmp_path):
    """The case that forced the two columns apart. `Base.stl` matching
    1,272 packs does not mean one of them is right, so a chooser has to
    let someone say so - and that answer is a person's answer whose
    outcome is "no pack". With provenance as a VALUE of the outcome
    column it was unrepresentable, and it failed silently: the trigger
    downgraded the row and the next pass re-offered it."""
    conn = _conn(tmp_path)
    job_id = _store(conn)
    object_id = library_db.list_print_job_objects(conn, job_id)[0]["id"]

    library_db.set_print_job_object_link(
        conn, object_id, model_id=None, pack_id=None, link_state="unmatched", confirmed=True
    )

    row = library_db.list_print_job_objects(conn, job_id)[0]
    assert row["pack_id"] is None
    assert row["confirmed_at"] is not None
    assert library_db.list_relinkable_print_job_objects(conn) == [], (
        "a person answered, so no pass may ask again"
    )


def test_a_derived_answer_is_not_confirmed(tmp_path):
    conn = _conn(tmp_path)
    pack_id, (model_id,) = _pack(conn, tmp_path)
    job_id = _store(conn)
    object_id = library_db.list_print_job_objects(conn, job_id)[0]["id"]

    library_db.set_print_job_object_link(
        conn, object_id, model_id=model_id, pack_id=pack_id, link_state="unique"
    )

    assert library_db.list_print_job_objects(conn, job_id)[0]["confirmed_at"] is None
    assert len(library_db.list_relinkable_print_job_objects(conn)) == 1


def test_relinking_away_from_a_pack_is_not_mistaken_for_the_pack_vanishing(tmp_path):
    """The trigger fires on an FK `SET NULL`, whose signature is that it
    writes `pack_id` and nothing else. A linking pass demoting a stale
    `unique` to `ambiguous` also nulls the pack - and must keep the
    answer it just worked out."""
    conn = _conn(tmp_path)
    pack_id, (model_id,) = _pack(conn, tmp_path)
    job_id = _store(conn)
    object_id = library_db.list_print_job_objects(conn, job_id)[0]["id"]
    library_db.set_print_job_object_link(
        conn, object_id, model_id=model_id, pack_id=pack_id, link_state="unique"
    )

    library_db.set_print_job_object_link(
        conn, object_id, model_id=None, pack_id=None, link_state="ambiguous"
    )

    assert library_db.list_print_job_objects(conn, job_id)[0]["link_state"] == "ambiguous"


def test_a_schema_21_confirmed_row_is_moved_onto_the_new_axis(tmp_path):
    """Nobody's answer is lost to the migration - a confirmed link is the
    one thing in these tables that a re-scan cannot reproduce."""
    conn = _conn(tmp_path)
    pack_id, (model_id,) = _pack(conn, tmp_path)
    job_id = _store(conn)
    object_id = library_db.list_print_job_objects(conn, job_id)[0]["id"]
    # Written the way schema 21 wrote it, straight past the store.
    with conn:
        conn.execute(
            "UPDATE print_job_objects SET link_state = 'confirmed', pack_id = ?, "
            "model_id = ?, confirmed_at = NULL WHERE id = ?",
            (pack_id, model_id, object_id),
        )
    conn.execute("PRAGMA user_version = 21")

    library_db.initialize_schema(conn)

    row = library_db.list_print_job_objects(conn, job_id)[0]
    assert row["link_state"] == "unique", "the outcome comes from what it points at"
    assert row["confirmed_at"] is not None
    assert row["pack_id"] == pack_id
    assert library_db.list_relinkable_print_job_objects(conn) == []


def test_a_schema_21_confirmed_row_with_no_pack_survives_as_an_answer(tmp_path):
    conn = _conn(tmp_path)
    job_id = _store(conn)
    object_id = library_db.list_print_job_objects(conn, job_id)[0]["id"]
    with conn:
        conn.execute(
            "UPDATE print_job_objects SET link_state = 'confirmed', confirmed_at = NULL WHERE id = ?",
            (object_id,),
        )
    conn.execute("PRAGMA user_version = 21")

    library_db.initialize_schema(conn)

    row = library_db.list_print_job_objects(conn, job_id)[0]
    assert (row["link_state"], row["pack_id"]) == ("unmatched", None)
    assert row["confirmed_at"] is not None


# --- schema 23: two technologies in one table --------------------------


def test_a_job_records_which_kind_of_machine_ran_it(tmp_path):
    conn = _conn(tmp_path)

    library_db.upsert_print_job(
        conn, path="/a/plate.pwmx", size_bytes=1, modified_at="2026-01-01T00:00:00+00:00",
        metadata=_metadata(technology="resin", filament_type=None, objects=()),
    )

    assert _print_job_at(conn, "/a/plate.pwmx")["technology"] == "resin"


def test_the_table_refuses_a_technology_it_does_not_recognise(tmp_path):
    """The same two words `packs.print_technology` uses, and no third -
    a row nothing can render is worse than a read that fails here."""
    conn = _conn(tmp_path)

    with pytest.raises(sqlite3.IntegrityError):
        library_db.upsert_print_job(
            conn, path="/a/x.sl1", size_bytes=1, modified_at="2026-01-01T00:00:00+00:00",
            metadata=_metadata(technology="sla"),
        )


def test_the_totals_count_each_material_in_its_own_unit(tmp_path):
    """Not one number. Every FDM job states grams; few resin jobs do,
    while all of them state a volume - so a single "material" total
    would be wrong by an unknowable amount and look authoritative.
    Filament in grams, resin in millilitres, neither converted into the
    other.
    """
    conn = _conn(tmp_path)
    library_db.upsert_print_job(
        conn, path="/a/one.gcode", size_bytes=1, modified_at="2026-01-01T00:00:00+00:00",
        metadata=_metadata(material_g=101.5, material_cm3=81.85),
    )
    library_db.upsert_print_job(
        conn, path="/a/two.pwmx", size_bytes=1, modified_at="2026-01-01T00:00:00+00:00",
        metadata=_metadata(technology="resin", material_g=None, material_cm3=5.5, objects=()),
    )

    totals = library_db.print_job_totals(conn)

    assert totals["jobs"] == 2
    assert totals["filament_grams"] == pytest.approx(101.5)
    assert totals["resin_ml"] == pytest.approx(5.5)


def test_the_technology_is_a_filter_of_its_own(tmp_path):
    conn = _conn(tmp_path)
    library_db.upsert_print_job(
        conn, path="/a/one.gcode", size_bytes=1, modified_at="2026-01-01T00:00:00+00:00", metadata=_metadata()
    )
    library_db.upsert_print_job(
        conn, path="/a/two.pwmx", size_bytes=1, modified_at="2026-01-02T00:00:00+00:00",
        metadata=_metadata(technology="resin", objects=()),
    )

    resin = library_db.list_print_jobs(conn, technology="resin")

    assert [row["path"] for row in resin] == ["/a/two.pwmx"]
    assert library_db.count_print_jobs_matching(conn, technology="fdm") == 1
    assert {row["value"]: row["n"] for row in library_db.print_job_facets(conn, "technology")} == {
        "fdm": 1,
        "resin": 1,
    }


def test_a_schema_22_table_is_renamed_in_place_and_keeps_its_rows(tmp_path):
    """The migration that could lose data if it were a rebuild.

    A print job's confirmed links are the one thing in these tables a
    re-scan cannot reproduce, so the three material columns are renamed
    with ALTER TABLE and the technology column added beside them -
    rather than the table being rebuilt under live rows.

    `technology` defaults to 'fdm' for what is already there, which is a
    fact rather than a guess: nothing before schema 23 could read
    anything but a `.gcode`.
    """
    conn = _conn(tmp_path)
    job_id = _store(conn)
    object_id = library_db.list_print_job_objects(conn, job_id)[0]["id"]
    library_db.set_print_job_object_link(
        conn, object_id, model_id=None, pack_id=None, link_state=library_db.UNMATCHED_LINK, confirmed=True
    )
    # Put the table back the way schema 22 left it.
    conn.execute("ALTER TABLE print_jobs DROP COLUMN technology")
    was_called = (
        ("material_cm3", "filament_cm3"),
        ("material_g", "filament_g"),
        ("material_cost", "filament_cost"),
    )
    for new, old in was_called:
        conn.execute(f"ALTER TABLE print_jobs RENAME COLUMN {new} TO {old}")
    conn.execute("PRAGMA user_version = 22")

    library_db.initialize_schema(conn)

    row = library_db.get_print_job(conn, job_id)
    assert row["technology"] == "fdm"
    assert row["material_g"] == 101.5
    assert row["material_cost"] == 2.03
    assert library_db.list_print_job_objects(conn, job_id)[0]["confirmed_at"] is not None
    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION


def test_replaying_the_rename_on_a_table_that_has_it_does_nothing(tmp_path):
    """Keyed on the columns, not on the version - the rule every
    migration here follows, so a replay is a no-op rather than an
    error."""
    conn = _conn(tmp_path)
    _store(conn)
    conn.execute("PRAGMA user_version = 22")

    library_db.initialize_schema(conn)

    assert _print_job_count(conn) == 1
    columns = {row[1] for row in conn.execute("PRAGMA table_info(print_jobs)")}
    assert "material_g" in columns and "filament_g" not in columns


# --- the chooser's candidates ----------------------


def _every_candidate_the_slow_way(conn, name):
    """What candidate_packs_for_object must answer: every model path in
    the library, compared in Python - the reference its faster shape
    must agree with."""
    wanted = name.rsplit("/", 1)[-1].lower()
    found = {}
    for row in conn.execute(
        "SELECT m.id, m.pack_id, m.relative_path, p.display_name FROM models m JOIN packs p ON p.id = m.pack_id "
        "ORDER BY p.display_name, m.relative_path"
    ):
        if row["relative_path"].rsplit("/", 1)[-1].lower() == wanted:
            found.setdefault(row["pack_id"], row["id"])
    return list(found.values())


@pytest.mark.parametrize("name", ["Base.stl", "base.STL", "Ärmel.stl", "ab.stl", "ab", "nothing_like_it.stl"])
def test_the_chooser_finds_what_the_full_scan_found(tmp_path, name):
    conn = _conn(tmp_path)
    _pack(conn, tmp_path, "Delta", models=("Presupported/Base.stl", "Base_v2.stl"))
    _pack(conn, tmp_path, "Alpha", models=("base.STL",))
    _pack(conn, tmp_path, "Gamma", models=("Basement.stl", "Base.stl.bak"))
    _pack(conn, tmp_path, "Beta", models=("Sleeves/ärmel.STL", "ab.stl"))
    _pack(conn, tmp_path, "Epsilon", models=("ab",))

    found = [row["model_id"] for row in library_db.candidate_packs_for_object(conn, name)]

    assert found == _every_candidate_the_slow_way(conn, name)


def test_the_chooser_answers_from_the_index_not_a_scan_of_every_pack(tmp_path):
    """987 ms at the target library for a name nothing matches, because
    every model path was read and sorted per ambiguous object."""
    conn = _conn(tmp_path)
    _pack(conn, tmp_path, "Alpha", models=("Presupported/Base.stl",))
    statements = []
    conn.set_trace_callback(statements.append)
    library_db.candidate_packs_for_object(conn, "Base.stl")
    conn.set_trace_callback(None)
    sql = next(statement for statement in statements if "FROM models_fts" in statement)

    plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql)]

    assert not [step for step in plan if step.startswith(("SCAN p", "SCAN m"))], plan
    assert any(step.startswith("SCAN f VIRTUAL TABLE") for step in plan), plan  # the MATCH
