"""Merging several packs into one (architecture.md, "Merging several
packs into one").

The guard that matters most here is not any single assertion - it is
that a merge PRESERVES model ids. `thumbnails` cascades from `models`,
so a merge implemented as delete-then-reinsert passes every count-based
test in this file and silently throws away every rendered thumbnail.
test_a_merge_keeps_every_thumbnail is the one that catches it.
"""

import errno
import shutil
from pathlib import Path

import pytest
from PIL import Image

from tests.unit.test_folder_moves import a_print_at, record_a_print
from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.execution import covers, library_moves, merge
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.naming.marketing_strings import load_default
from omnichest3d.planning import pack_renames


@pytest.fixture
def config(tmp_path) -> Config:
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


@pytest.fixture
def conn(config):
    connection = library_db.connect(config.config_path)
    library_db.initialize_schema(connection)
    yield connection
    connection.close()


def _seed(conn, config, name, *, category=UNSORTED_CATEGORY_NAME, models=("model.stl",), images=()):
    dest = Path(config.stl_out_path) / category / name
    dest.mkdir(parents=True)
    for relative in models:
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"solid x")
    for relative in images:
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\xff\xd8\xff\xe0jpeg")
    record = UnitRecord(
        unit_id=f"unit-{category}-{name}",
        display_name=name,
        kind="single_archive",
        sources=[f"/stl_dl/{name}.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    return pack_id, dest


def _plan(conn, config, pack_ids, *, name="Merged", category=UNSORTED_CATEGORY_NAME):
    return merge.plan_merge(conn, config, pack_ids=pack_ids, category=category, folder_name=name)


# --- the suggested name ---


def test_the_suggestion_is_the_longest_shared_word_run():
    # The real four packs: two start with the vendor, two with the
    # product, so a common PREFIX finds nothing at all.
    assert merge.suggest_folder_name([
        "Warden Michael Jameson Sculpture (One Piece)",
        "Michael Jameson Sculpture Medium Cuts (Saturn Size)",
        "Michael Jameson Sculpture Full Piece (Big Printers)",
        "Warden Michael Jameson Sculpture (Images)",
    ]) == "Michael Jameson Sculpture"


def test_the_suggestion_survives_words_in_a_different_order():
    # This pair is the near-miss that a rule about the names' first words
    # alone would take for one pack.
    assert merge.suggest_folder_name([
        "Warden - Rigborn Portrait Bust (Images)",
        "Warden - Rigborn Bust Portrait (Non Supported)",
    ]) == "Warden - Rigborn"


def test_the_suggestion_falls_back_to_the_first_name_when_nothing_is_shared():
    assert merge.suggest_folder_name(["Alpha", "Beta"]) == "Alpha"


# --- refusals, all before anything moves ---


def test_fewer_than_two_packs_is_refused(conn, config):
    pack_id, _ = _seed(conn, config, "alone")
    with pytest.raises(merge.MergeRefused, match="at least 2"):
        _plan(conn, config, [pack_id])


def test_the_same_pack_twice_is_still_one_pack(conn, config):
    pack_id, _ = _seed(conn, config, "alone")
    with pytest.raises(merge.MergeRefused, match="at least 2"):
        _plan(conn, config, [pack_id, pack_id])


def test_an_unknown_pack_is_refused(conn, config):
    pack_id, _ = _seed(conn, config, "one")
    with pytest.raises(merge.MergeRefused, match="no longer in the library"):
        _plan(conn, config, [pack_id, 999999])


@pytest.mark.parametrize(
    "name",
    ["", "   ", "a/b", "..", ".hidden", "_img_", "_orphaned_20260101", "x" * 300],
)
def test_an_unusable_folder_name_is_refused(conn, config, name):
    a, _ = _seed(conn, config, "one")
    b, _ = _seed(conn, config, "two")
    with pytest.raises(merge.MergeRefused):
        _plan(conn, config, [a, b], name=name)


@pytest.mark.parametrize("name", ["", "a/b", "..", ".hidden", "_img_"])
def test_an_unusable_category_is_refused(conn, config, name):
    a, _ = _seed(conn, config, "one")
    b, _ = _seed(conn, config, "two")
    with pytest.raises(merge.MergeRefused):
        _plan(conn, config, [a, b], category=name)


def test_a_reserved_name_is_refused_because_reconcile_would_skip_it(conn, config):
    """Not cosmetic: reconcile's _is_skippable ignores these, so a pack
    merged into one would be on disk, in the database, and never
    reconciled again."""
    a, _ = _seed(conn, config, "one")
    b, _ = _seed(conn, config, "two")
    with pytest.raises(merge.MergeRefused, match="reserves"):
        _plan(conn, config, [a, b], name="_orphaned_batch")


def test_an_existing_destination_is_refused(conn, config):
    a, _ = _seed(conn, config, "one")
    b, _ = _seed(conn, config, "two")
    (Path(config.stl_out_path) / UNSORTED_CATEGORY_NAME / "Taken").mkdir(parents=True)
    with pytest.raises(merge.MergeRefused, match="already exists"):
        _plan(conn, config, [a, b], name="Taken")


def test_a_pack_whose_folder_is_gone_is_refused(conn, config):
    a, folder = _seed(conn, config, "one")
    b, _ = _seed(conn, config, "two")
    import shutil

    shutil.rmtree(folder)
    with pytest.raises(merge.MergeRefused, match="not on disk"):
        _plan(conn, config, [a, b])


def test_a_row_at_the_wrong_depth_is_refused(conn, config):
    """The depth guard is what makes a merge unable to swallow a whole
    CATEGORY - paths.pack_folder_within_library, same check Delete Pack
    makes."""
    a, _ = _seed(conn, config, "one")
    b, _ = _seed(conn, config, "two")
    conn.execute(
        "UPDATE packs SET stl_out_path = ? WHERE id = ?",
        (str(Path(config.stl_out_path) / UNSORTED_CATEGORY_NAME), a),
    )
    conn.commit()
    with pytest.raises(merge.MergeRefused, match="levels below its library's root"):
        _plan(conn, config, [a, b])


# --- the plan ---


def test_two_packs_with_the_same_folder_name_get_distinct_subfolders(conn, config):
    a, _ = _seed(conn, config, "Dragon", category="Fantasy")
    b, _ = _seed(conn, config, "Dragon", category="Games")
    plan = _plan(conn, config, [a, b])
    assert [source.subfolder for source in plan.sources] == ["Dragon", "Dragon (Games)"]
    assert any("appears twice" in note for note in plan.notes)


def test_a_cross_category_merge_says_so(conn, config):
    a, _ = _seed(conn, config, "one", category="Fantasy")
    b, _ = _seed(conn, config, "two", category="Games")
    plan = _plan(conn, config, [a, b], category="Fantasy")
    assert any("Fantasy" in note and "Games" in note for note in plan.notes)


def test_a_new_category_is_announced(conn, config):
    a, _ = _seed(conn, config, "one")
    b, _ = _seed(conn, config, "two")
    plan = _plan(conn, config, [a, b], category="Brand New")
    assert plan.category_is_new
    assert any("new category" in note for note in plan.notes)


def test_a_new_category_folder_gets_the_library_mode(conn, config):
    # architecture.md, "Library permissions".
    a, _ = _seed(conn, config, "one")
    b, _ = _seed(conn, config, "two")

    result = merge.apply_merge(conn, config, _plan(conn, config, [a, b], category="Brand New"), merged_by=None)

    assert result.destination.parent.name == "Brand New"
    assert result.destination.parent.stat().st_mode & 0o777 == 0o777


def test_list_categories_reads_the_filesystem(conn, config):
    _seed(conn, config, "one", category="Fantasy")
    _seed(conn, config, "two", category="Games")
    (Path(config.stl_out_path) / ".Trash-1000").mkdir()
    assert merge.list_categories(Path(config.stl_out_path)) == ["Fantasy", "Games"]


# --- applying it ---


def test_a_merge_produces_one_pack_holding_every_model(conn, config):
    a, _ = _seed(conn, config, "One Piece", models=("a.stl", "sub/b.stl"))
    b, _ = _seed(conn, config, "Images", models=(), images=("photo.jpg",))
    c, _ = _seed(conn, config, "Medium Cuts", models=("c.stl",))

    result = merge.apply_merge(conn, config, _plan(conn, config, [a, b, c], name="Whole Thing"), merged_by=None)

    assert library_db.get_pack(conn, a) is None
    assert library_db.get_pack(conn, b) is None
    assert library_db.get_pack(conn, c) is None
    merged = library_db.get_pack(conn, result.pack_id)
    assert merged["display_name"] == "Whole Thing"
    assert merged["kind"] == library_db.MERGED_PACK_KIND
    paths = [row["relative_path"] for row in library_db.list_models(conn, result.pack_id)]
    assert paths == ["Medium Cuts/c.stl", "One Piece/a.stl", "One Piece/sub/b.stl"]
    assert result.counts.models_moved == 3


def test_a_merges_folder_name_is_the_name_chosen_for_it(conn, config):
    """Typed by a person, on the merge form or as a pack set's name, so
    the naming rules never rename it, as they never rename a pack renamed
    on its page."""
    a, _ = _seed(conn, config, "Knight A", models=("a.stl",))
    b, _ = _seed(conn, config, "Knight B", models=("b.stl",))
    assert library_db.get_pack(conn, a)["chosen_name"] is None

    result = merge.apply_merge(conn, config, _plan(conn, config, [a, b], name="KNIGHTS_OF_OLD v2"), merged_by=None)

    assert library_db.get_pack(conn, result.pack_id)["chosen_name"] == "KNIGHTS_OF_OLD v2"
    library = library_db.get_pack(conn, result.pack_id)["folder_id"]
    worked = pack_renames.work_out(pack_renames.pack_folders(conn, library), load_default(), pack_renames.DEFAULT_RULES)
    assert not worked.renames
    assert [held.old_name for held in worked.held] == ["KNIGHTS_OF_OLD v2"]


def test_schema_84_gives_each_merged_pack_its_own_name_as_the_one_chosen(conn, config):
    """The merged packs a library holds were named by a person too; a
    pack that was not merged, and a merged one given another name by a
    person since, keep what they had."""
    merged = merge.apply_merge(
        conn,
        config,
        _plan(conn, config, [_seed(conn, config, n)[0] for n in ("Orc A", "Orc B")], name="ORC_WARBAND v2"),
        merged_by=None,
    ).pack_id
    renamed = merge.apply_merge(
        conn,
        config,
        _plan(conn, config, [_seed(conn, config, n)[0] for n in ("Elf A", "Elf B")], name="Elves"),
        merged_by=None,
    ).pack_id
    single, _ = _seed(conn, config, "Lone_Wolf")
    conn.execute("UPDATE packs SET chosen_name = NULL WHERE id = ?", (merged,))
    library_db.choose_pack_name(conn, renamed, "Wood Elves")
    conn.execute("PRAGMA user_version = 83")
    conn.commit()

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 84
    chosen = dict(conn.execute("SELECT id, chosen_name FROM packs"))
    assert chosen == {merged: "ORC_WARBAND v2", renamed: "Wood Elves", single: None}


def test_a_merge_moves_the_folders_and_leaves_nothing_behind(conn, config):
    a, folder_a = _seed(conn, config, "One Piece")
    b, folder_b = _seed(conn, config, "Images", models=(), images=("photo.jpg",))

    result = merge.apply_merge(conn, config, _plan(conn, config, [a, b], name="Whole Thing"), merged_by=None)

    assert not folder_a.exists()
    assert not folder_b.exists()
    assert (result.destination / "One Piece" / "model.stl").is_file()
    assert (result.destination / "Images" / "photo.jpg").is_file()
    # architecture.md, "Library permissions".
    assert result.destination.stat().st_mode & 0o777 == 0o777


def test_a_merge_keeps_every_thumbnail(conn, config):
    """The reason merge_packs re-points models instead of re-creating
    them. `thumbnails` cascades from `models`, which cascades from
    `packs` - so deleting the old rows first loses every render."""
    a, _ = _seed(conn, config, "One Piece", models=("a.stl",))
    b, _ = _seed(conn, config, "Medium Cuts", models=("c.stl",))
    model_ids = [row["id"] for pack in (a, b) for row in library_db.list_models(conn, pack)]
    for model_id in model_ids:
        library_db.record_thumbnail(conn, model_id, b"png-bytes")

    result = merge.apply_merge(conn, config, _plan(conn, config, [a, b]), merged_by=None)

    surviving = [row["id"] for row in library_db.list_models(conn, result.pack_id)]
    assert sorted(surviving) == sorted(model_ids)
    for model_id in model_ids:
        assert library_db.get_thumbnail_data(conn, model_id) == b"png-bytes"


def test_a_merge_keeps_printed_status_and_printer_assignments(conn, config):
    a, _ = _seed(conn, config, "One Piece", models=("a.stl",))
    b, _ = _seed(conn, config, "Medium Cuts", models=("c.stl",))
    printer_id = library_db.add_printer(conn, name="Saturn", printer_type="resin")
    model_id = library_db.list_models(conn, a)[0]["id"]
    library_db.set_model_printed_status(conn, model_id, "successful", printer_id=printer_id)

    result = merge.apply_merge(conn, config, _plan(conn, config, [a, b]), merged_by=None)

    moved = {row["id"]: row for row in library_db.list_models(conn, result.pack_id)}
    assert moved[model_id]["printed_status"] == "successful"
    assert moved[model_id]["printer_id"] == printer_id


def test_a_print_recorded_in_a_merged_pack_follows_it_into_its_subfolder(conn, config):
    """The link names the model, which keeps its id, and the pack, now
    the merged one."""
    a, a_dir = _seed(conn, config, "One Piece", models=("a.stl",))
    b, b_dir = _seed(conn, config, "Medium Cuts", models=("c.stl",))
    model_id = library_db.list_models(conn, a)[0]["id"]
    job = record_a_print(conn, a_dir / "a.gcode", model_id, a)
    other = record_a_print(conn, b_dir / "Prints" / "c.gcode", library_db.list_models(conn, b)[0]["id"], b)

    result = merge.apply_merge(conn, config, _plan(conn, config, [a, b]), merged_by=None)

    merged = Path(library_db.get_pack(conn, result.pack_id)["stl_out_path"])
    assert (merged / "One Piece" / "a.gcode").is_file()
    assert a_print_at(conn, job) == (str(merged / "One Piece" / "a.gcode"), model_id, result.pack_id)
    assert a_print_at(conn, other)[0] == str(merged / "Medium Cuts" / "Prints" / "c.gcode")
    # The link a person confirmed is still theirs: deleting the old pack
    # row used to void it.
    state = conn.execute("SELECT link_state, confirmed_at FROM print_job_objects WHERE print_job_id = ?", (job,))
    assert tuple(state.fetchone()) == ("confirmed", "x")


def test_a_tag_a_viewer_hid_stays_hidden_for_them_on_the_merged_pack(conn, config):
    a, _ = _seed(conn, config, "One Piece")
    b, _ = _seed(conn, config, "Medium Cuts")
    admin = library_db.add_user(conn, "owner", role="admin")
    viewer = library_db.add_user(conn, "reader", role="viewer")
    tag_id, _ = library_db.add_tag_to_packs(conn, [a, b], "paint later", user_id=admin)
    conn.execute(
        "INSERT INTO pack_tag_hidden (user_id, pack_id, tag_id, hidden_at) VALUES (?, ?, ?, 'x')", (viewer, a, tag_id)
    )
    conn.commit()

    result = merge.apply_merge(conn, config, _plan(conn, config, [a, b]), merged_by=admin)

    hidden = conn.execute("SELECT user_id, tag_id FROM pack_tag_hidden WHERE pack_id = ?", (result.pack_id,))
    assert [tuple(row) for row in hidden] == [(viewer, tag_id)]


def test_pack_marks_come_across_and_a_collision_is_reported(conn, config):
    a, _ = _seed(conn, config, "One Piece")
    b, _ = _seed(conn, config, "Medium Cuts")
    user_id = library_db.add_user(conn, "owner", role="admin")
    library_db.add_mark(conn, user_id, "favorite", pack_id=a)
    library_db.add_mark(conn, user_id, "favorite", pack_id=b)

    result = merge.apply_merge(conn, config, _plan(conn, config, [a, b]), merged_by=None)

    assert result.counts.marks_moved == 1
    # The same user cannot favorite one pack twice, and the merge says so
    # rather than pretending both survived.
    assert result.counts.marks_dropped == 1
    assert library_db.pack_marks_for_user(conn, result.pack_id, user_id) == (True, False)


def test_tags_come_across_attached_by_the_admin_who_merged(conn, config):
    """The author of every tag the merged pack carries is the admin
    performing the merge. Until then the rows came across with no author
    at all - and two packs carrying one tag from two authors could only
    ever keep one of them."""
    a, _ = _seed(conn, config, "One Piece")
    b, _ = _seed(conn, config, "Medium Cuts")
    admin = library_db.add_user(conn, "owner", role="admin")
    viewer = library_db.add_user(conn, "kid", role="viewer")
    library_db.add_tag_to_packs(conn, [a], "Pirates", user_id=viewer)
    library_db.add_tag_to_packs(conn, [a], "Anime", user_id=viewer)
    library_db.add_tag_to_packs(conn, [b], "Anime", user_id=admin)

    result = merge.apply_merge(conn, config, _plan(conn, config, [a, b]), merged_by=admin)

    rows = conn.execute(
        "SELECT t.name, pt.created_by, pt.created_at FROM pack_tags pt JOIN tags t ON t.id = pt.tag_id "
        "WHERE pt.pack_id = ? ORDER BY t.name",
        (result.pack_id,),
    ).fetchall()
    assert [(name, by) for name, by, _at in rows] == [("Anime", admin), ("Pirates", admin)]
    assert all(at for _name, _by, at in rows)
    # The NAME stays whoever invented it: only the attachments are new.
    assert conn.execute("SELECT created_by FROM tags WHERE name = 'Pirates'").fetchone()[0] == viewer


def test_partial_extraction_records_come_across_re_prefixed(conn, config):
    a, _ = _seed(conn, config, "One Piece")
    b, _ = _seed(conn, config, "Medium Cuts")
    library_db.record_pack_missing_files(conn, a, [("lost.stl", 1234, "absent")])

    result = merge.apply_merge(conn, config, _plan(conn, config, [a, b]), merged_by=None)

    missing = library_db.list_pack_missing_files(conn, result.pack_id)
    assert [(row["relative_path"], row["size_bytes"], row["reason"]) for row in missing] == [
        ("One Piece/lost.stl", 1234, "absent")
    ]


def test_the_content_index_comes_across_re_prefixed_without_a_read(conn, config):
    """The files did not change, only the folder they sit in, so a merge
    re-points their rows rather than reading them."""
    from omnichest3d.execution import content_index

    a, a_dir = _seed(conn, config, "One Piece")
    b, b_dir = _seed(conn, config, "Medium Cuts", models=("x.stl", "y.stl"))
    content_index.index_pack(conn, a, a_dir)
    content_index.index_pack(conn, b, b_dir)
    hashes = {f.sha256 for pid in (a, b) for f in library_db.pack_files(conn, pid)}

    result = merge.apply_merge(conn, config, _plan(conn, config, [a, b]), merged_by=None)

    rows = library_db.pack_files(conn, result.pack_id)
    assert sorted(f.relative_path for f in rows) == [
        "Medium Cuts/x.stl",
        "Medium Cuts/y.stl",
        "One Piece/model.stl",
    ]
    assert {f.sha256 for f in rows} == hashes
    indexed = conn.execute("SELECT files_indexed_at FROM packs WHERE id = ?", (result.pack_id,)).fetchone()[0]
    assert indexed is not None


def test_a_merge_with_an_unindexed_member_is_left_for_the_next_pass(conn, config):
    from omnichest3d.execution import content_index

    a, a_dir = _seed(conn, config, "Indexed")
    b, _ = _seed(conn, config, "Never Read")
    content_index.index_pack(conn, a, a_dir)

    result = merge.apply_merge(conn, config, _plan(conn, config, [a, b]), merged_by=None)

    indexed = conn.execute("SELECT files_indexed_at FROM packs WHERE id = ?", (result.pack_id,)).fetchone()[0]
    assert indexed is None
    assert [f.relative_path for f in library_db.pack_files(conn, result.pack_id)] == ["Indexed/model.stl"]


def test_the_merged_row_folds_what_it_can_and_drops_what_it_cannot(conn, config):
    a, _ = _seed(conn, config, "One Piece")
    b, _ = _seed(conn, config, "Medium Cuts")
    library_db.set_pack_print_technology(conn, a, "resin")
    library_db.set_pack_print_technology(conn, b, "fdm")
    earliest = min(library_db.get_pack(conn, pack)["accepted_at"] for pack in (a, b))

    result = merge.apply_merge(conn, config, _plan(conn, config, [a, b]), merged_by=None)

    merged = library_db.get_pack(conn, result.pack_id)
    assert merged["print_technology"] == "both"
    # The content did not arrive today; only the row did.
    assert merged["accepted_at"] == earliest
    # A merged pack has no single source archive, and a false match here
    # makes a later run DELETE an unrelated download.
    assert merged["source_hash"] is None
    assert merged["unit_id"].startswith("merged-")
    assert merged["run_id"].startswith("merge-")


def test_the_confirmation_says_the_merged_pack_is_hidden_when_one_merged_is(conn, config):
    """Hidden when any of them was, and said first."""
    a, _ = _seed(conn, config, "One Piece")
    b, _ = _seed(conn, config, "Medium Cuts")
    c, _ = _seed(conn, config, "Full Piece")
    assert not any("hidden" in note for note in _plan(conn, config, [a, b, c]).notes)

    library_db.set_pack_hidden(conn, [a], hidden=True)
    assert "“One Piece” is hidden, so the merged pack is hidden too" in _plan(conn, config, [a, b, c]).notes

    library_db.set_pack_hidden(conn, [b], hidden=True)
    assert "2 of these packs are hidden, so the merged pack is hidden too" in _plan(conn, config, [a, b, c]).notes


@pytest.mark.parametrize(
    "values,expected",
    [
        ([None, None], None),
        (["resin", None], "resin"),
        (["fdm", "fdm"], "fdm"),
        (["resin", "fdm"], "both"),
        (["both", "resin"], "both"),
    ],
)
def test_print_technology_folding(values, expected):
    assert merge._fold_print_technology(values) == expected


def test_an_admin_chosen_cover_is_carried_across_re_prefixed(conn, config):
    a, folder_a = _seed(conn, config, "Images", models=(), images=("photo.jpg",))
    b, _ = _seed(conn, config, "One Piece")
    conn.execute(
        "INSERT INTO pack_covers (pack_id, relative_path, source, source_sha1) VALUES (?, ?, 'admin', 'sha')",
        (a, "photo.jpg"),
    )
    conn.commit()

    result = merge.apply_merge(conn, config, _plan(conn, config, [a, b]), merged_by=None)

    cover = library_db.get_pack_cover(conn, result.pack_id)
    assert cover["relative_path"] == "Images/photo.jpg"
    assert cover["source"] == "admin"


def test_an_admin_chosen_video_cover_is_carried_as_its_video(conn, config, make_video):
    """The merge carried the poster's path alone, so the cover became a
    still picture of a poster left in the subfolder's `_img_`, with the
    video's hash, no hover and no mark in Choose cover. Carried as Move
    to category carries it: the video, and a poster of the merged pack's
    own, drawn at once."""
    a, folder_a = _seed(conn, config, "Turntable")
    b, _ = _seed(conn, config, "Extras")
    make_video(folder_a / "clips" / "turn.mp4")
    poster, drawn = covers.draw_video_cover(folder_a, "clips/turn.mp4")
    digest = covers.sha1_of(folder_a / "clips/turn.mp4")
    library_db.set_pack_cover(conn, a, poster, covers.COVER_SOURCE_ADMIN, digest, video_path="clips/turn.mp4")
    library_db.record_pack_cover_thumbnail(conn, a, drawn.image)

    result = merge.apply_merge(conn, config, _plan(conn, config, [a, b]), merged_by=None)

    cover = library_db.get_pack_cover(conn, result.pack_id)
    assert (cover["relative_path"], cover["video_path"], cover["source"]) == (
        "_img_/Turntable/clips/turn.poster.jpg",
        "Turntable/clips/turn.mp4",
        covers.COVER_SOURCE_ADMIN,
    )
    assert cover["source_sha1"] == covers.sha1_of(result.destination / "Turntable/clips/turn.mp4")
    assert (result.destination / "_img_/Turntable/clips/turn.poster.jpg").is_file()
    assert library_db.get_pack_cover_data(conn, result.pack_id) is not None


def test_a_carried_cover_is_drawn_at_once(conn, config):
    """Its bytes went with the pack it came from: until the cover backfill
    ran, the merged pack's card had no picture, where a cover the merge
    found was drawn at once."""
    a, folder_a = _seed(conn, config, "Images", models=())
    b, _ = _seed(conn, config, "One Piece")
    Image.new("RGB", (300, 200), (200, 60, 60)).save(folder_a / "photo.jpg")
    library_db.set_pack_cover(conn, a, "photo.jpg", covers.COVER_SOURCE_ADMIN, covers.sha1_of(folder_a / "photo.jpg"))

    result = merge.apply_merge(conn, config, _plan(conn, config, [a, b]), merged_by=None)

    assert library_db.get_pack_cover(conn, result.pack_id)["generated_at"] is not None
    assert library_db.get_pack_cover_data(conn, result.pack_id) is not None


def test_two_admin_covers_carry_neither(conn, config):
    a, _ = _seed(conn, config, "Images", models=(), images=("photo.jpg",))
    b, _ = _seed(conn, config, "More Images", models=(), images=("other.jpg",))
    for pack_id, path in ((a, "photo.jpg"), (b, "other.jpg")):
        conn.execute(
            "INSERT INTO pack_covers (pack_id, relative_path, source, source_sha1) "
            "VALUES (?, ?, 'admin', ?)",
            (pack_id, path, f"sha-{pack_id}"),
        )
    conn.commit()
    plan = _plan(conn, config, [a, b])

    assert plan.carried_cover is None
    assert any("admin-chosen cover" in note for note in plan.notes)


def test_a_merge_into_a_new_category_creates_the_folder(conn, config):
    a, _ = _seed(conn, config, "one")
    b, _ = _seed(conn, config, "two")

    result = merge.apply_merge(conn, config, _plan(conn, config, [a, b], category="Sculptures"), merged_by=None)

    assert result.destination == Path(config.stl_out_path) / "Sculptures" / "Merged"
    assert result.destination.is_dir()


def test_a_failed_move_puts_everything_back_and_records_nothing(conn, config, monkeypatch):
    a, folder_a = _seed(conn, config, "One Piece")
    b, folder_b = _seed(conn, config, "Medium Cuts")
    plan = _plan(conn, config, [a, b])

    calls = {"n": 0}
    real_move = library_moves.move

    def flaky(source, target, config_path):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk went away")
        real_move(source, target, config_path)

    # Patched on the shared module merge now calls through, so the
    # rollback path being exercised is the one every folder-moving
    # feature uses.
    monkeypatch.setattr(library_moves, "move", flaky)
    with pytest.raises(merge.MergeRefused, match="could not move"):
        merge.apply_merge(conn, config, plan, merged_by=None)

    assert folder_a.is_dir() and (folder_a / "model.stl").is_file()
    assert folder_b.is_dir() and (folder_b / "model.stl").is_file()
    assert not plan.destination.exists()
    assert library_db.get_pack(conn, a) is not None
    assert library_db.get_pack(conn, b) is not None
    assert library_db.find_pack_by_stl_out_path(conn, str(plan.destination)) is None


def test_a_failed_database_write_puts_the_folders_back(conn, config, monkeypatch):
    """The database half is one transaction, so a failure there leaves no
    rows - but the folders have already moved, and leaving them moved
    would hand reconcile a folder to adopt as a brand-new pack."""
    a, folder_a = _seed(conn, config, "One Piece")
    b, folder_b = _seed(conn, config, "Medium Cuts")
    plan = _plan(conn, config, [a, b])

    def boom(*args, **kwargs):
        raise library_db.PackConflictError("nope")

    monkeypatch.setattr(library_db, "merge_packs", boom)
    with pytest.raises(library_db.PackConflictError):
        merge.apply_merge(conn, config, plan, merged_by=None)

    assert (folder_a / "model.stl").is_file()
    assert (folder_b / "model.stl").is_file()
    assert not plan.destination.exists()
    assert library_db.get_pack(conn, a) is not None


# --- a pack's files in the merged pack itself ---


def test_a_pack_at_the_root_puts_its_files_beside_the_other_folders(conn, config):
    """An archive and a `.3mf` downloaded beside it, one pack set - "the
    .3mf file should be added to the pack set as a file in the root of
    the new pack set"."""
    from omnichest3d.execution import content_index

    a, a_dir = _seed(conn, config, "Street Food Style", models=("body.stl", "parts/arm.stl"))
    b, b_dir = _seed(conn, config, "Not From Mars RTG", models=("Not+From+Mars+RTG.3mf",))
    content_index.index_pack(conn, a, a_dir)
    content_index.index_pack(conn, b, b_dir)
    model_id = library_db.list_models(conn, b)[0]["id"]
    library_db.record_thumbnail(conn, model_id, b"png-bytes")
    plan = merge.plan_merge(
        conn, config, pack_ids=[a, b], category=UNSORTED_CATEGORY_NAME, folder_name="Not From Mars Alien",
        at_root=[b],
    )
    assert [(source.subfolder, source.at_root) for source in plan.sources] == [
        ("Street Food Style", False),
        ("", True),
    ]

    result = merge.apply_merge(conn, config, plan, merged_by=None)

    assert sorted(p.name for p in result.destination.iterdir()) == ["Not+From+Mars+RTG.3mf", "Street Food Style"]
    assert not a_dir.exists() and not b_dir.exists()
    paths = [row["relative_path"] for row in library_db.list_models(conn, result.pack_id)]
    assert paths == ["Not+From+Mars+RTG.3mf", "Street Food Style/body.stl", "Street Food Style/parts/arm.stl"]
    assert sorted(f.relative_path for f in library_db.pack_files(conn, result.pack_id)) == paths
    # Re-pointed, so it keeps its id and its thumbnail.
    assert library_db.get_thumbnail_data(conn, model_id) == b"png-bytes"


def test_a_print_in_a_pack_at_the_root_follows_it_there(conn, config):
    a, _ = _seed(conn, config, "Street Food Style", models=("a.stl",))
    b, b_dir = _seed(conn, config, "RTG", models=("rtg.3mf",))
    model_id = library_db.list_models(conn, b)[0]["id"]
    job = record_a_print(conn, b_dir / "rtg.gcode", model_id, b)
    plan = merge.plan_merge(
        conn, config, pack_ids=[a, b], category=UNSORTED_CATEGORY_NAME, folder_name="Alien", at_root=[b]
    )

    result = merge.apply_merge(conn, config, plan, merged_by=None)

    assert a_print_at(conn, job) == (str(result.destination / "rtg.gcode"), model_id, result.pack_id)


def test_a_pack_whose_name_is_taken_at_the_root_keeps_a_folder_of_its_own(conn, config):
    """Nothing in the merged pack is renamed, and nothing goes in a folder
    that was another pack's: compared ignoring letter case, as Windows
    sees the share."""
    a, _ = _seed(conn, config, "Street Food Style", models=("a.stl",))
    b, _ = _seed(conn, config, "RTG", models=("street food style",))
    plan = merge.plan_merge(
        conn, config, pack_ids=[a, b], category=UNSORTED_CATEGORY_NAME, folder_name="Alien", at_root=[b]
    )

    assert [(source.subfolder, source.at_root) for source in plan.sources] == [
        ("Street Food Style", False),
        ("RTG", False),
    ]
    assert "“street food style” is already in the merged pack, so “RTG” keeps a folder of its own" in plan.notes
    result = merge.apply_merge(conn, config, plan, merged_by=None)
    assert (result.destination / "RTG" / "street food style").is_file()


def test_a_failed_move_puts_the_files_of_a_pack_at_the_root_back(conn, config, monkeypatch):
    a, folder_a = _seed(conn, config, "One Piece")
    b, folder_b = _seed(conn, config, "RTG", models=("one.3mf", "two.3mf"))
    plan = merge.plan_merge(
        conn, config, pack_ids=[a, b], category=UNSORTED_CATEGORY_NAME, folder_name="Alien", at_root=[b]
    )
    calls = {"n": 0}
    real_move = library_moves.move

    def flaky(source, target, config_path):
        calls["n"] += 1
        if calls["n"] == 3:
            raise OSError("disk went away")
        real_move(source, target, config_path)

    monkeypatch.setattr(library_moves, "move", flaky)
    with pytest.raises(merge.MergeRefused, match="could not move"):
        merge.apply_merge(conn, config, plan, merged_by=None)

    assert (folder_a / "model.stl").is_file()
    assert sorted(p.name for p in folder_b.iterdir()) == ["one.3mf", "two.3mf"]
    assert not plan.destination.exists()
    assert library_db.get_pack(conn, b) is not None


# --- a merge a restart cut off ---


class _Cut(BaseException):
    """What a restart is to the merge: nothing in it catches this."""


def _cut(*_args, **_kwargs):
    raise _Cut


def _records(config) -> list[Path]:
    return sorted((Path(config.config_path) / merge.IN_HAND).glob("*.json"))


def _merge_cut_at(conn, config, monkeypatch, plan, at: str, merged_by=None) -> None:
    """`plan` carried out by a server that stops `at` a step of it."""
    with monkeypatch.context() as patched:
        if at == "the first move":
            patched.setattr(library_moves, "move", _cut)
        elif at == "the second move":
            real, calls = library_moves.move, []

            def move(source, target, config_path):
                calls.append(1)
                if len(calls) == 2:
                    raise _Cut
                real(source, target, config_path)

            patched.setattr(library_moves, "move", move)
        elif at == "the rows":
            patched.setattr(library_db, "merge_packs", _cut)
        else:
            patched.setattr(merge, "_finish", _cut)
        with pytest.raises(_Cut):
            merge.apply_merge(conn, config, plan, merged_by=merged_by)
    assert len(_records(config)) == 1


@pytest.mark.parametrize("at", ["the first move", "the second move", "the rows", "the cover"])
def test_a_merge_cut_off_is_finished_at_the_next_start(conn, config, monkeypatch, at):
    """It left folders moved and rows not: half a merged pack, or every
    model in two rows, the tags and thumbnails on the old one."""
    a, folder_a = _seed(conn, config, "Hero A", models=("body.stl", "arm.stl"))
    b, _folder_b = _seed(conn, config, "Hero B", models=("base.stl",), images=("painted.jpg",))
    loose, loose_folder = _seed(conn, config, "Sword", models=("sword.stl",))
    models = {m["id"] for pack in (a, b, loose) for m in library_db.list_models(conn, pack)}
    library_db.add_tag_to_packs(conn, [a], "painted", user_id=None)
    admin = library_db.add_user(conn, "owner", "admin")
    plan = merge.plan_merge(
        conn, config, pack_ids=[a, b, loose], category="Games", folder_name="Hero", at_root=[loose]
    )

    _merge_cut_at(conn, config, monkeypatch, plan, at, merged_by=admin)
    finished = merge.settle(conn, config)

    destination = Path(config.stl_out_path) / "Games" / "Hero"
    assert finished == [f"the merge of 3 packs into {destination}"]
    (pack,) = library_db.list_packs(conn)
    assert (pack["stl_out_path"], pack["category"]) == (str(destination), "Games")
    assert {m["id"] for m in library_db.list_models(conn, pack["id"])} == models
    assert sorted(m["relative_path"] for m in library_db.list_models(conn, pack["id"])) == [
        "Hero A/arm.stl", "Hero A/body.stl", "Hero B/base.stl", "sword.stl",
    ]
    assert [tag["name"] for tag in library_db.tags_for_pack(conn, pack["id"], user_id=admin)] == ["painted"]
    assert library_db.get_pack_cover(conn, pack["id"])["relative_path"] == "Hero B/painted.jpg"
    assert not folder_a.exists() and not loose_folder.exists()
    assert _records(config) == [] and merge.settle(conn, config) == []


def test_a_merge_that_cannot_be_finished_is_put_back(conn, config, monkeypatch, caplog):
    a, folder_a = _seed(conn, config, "Hero A")
    b, folder_b = _seed(conn, config, "Hero B")
    c, folder_c = _seed(conn, config, "Hero C")
    plan = _plan(conn, config, [a, b, c], name="Hero", category="Games")
    _merge_cut_at(conn, config, monkeypatch, plan, "the second move")
    shutil.rmtree(folder_c)  # Deleted on the share before the server started.

    assert merge.settle(conn, config) == []

    assert folder_a.is_dir() and folder_b.is_dir()
    assert {pack["stl_out_path"] for pack in library_db.list_packs(conn)} == {
        str(folder) for folder in (folder_a, folder_b, folder_c)
    }
    # The category and the pack's folder were this merge's own.
    assert not (Path(config.stl_out_path) / "Games").exists()
    assert "could not finish the merge into" in caplog.text
    assert _records(config) == []


def test_a_merge_in_a_library_that_is_not_there_waits_for_a_later_start(conn, config, monkeypatch, tmp_path):
    a, _ = _seed(conn, config, "Hero A")
    b, _ = _seed(conn, config, "Hero B")
    _merge_cut_at(conn, config, monkeypatch, _plan(conn, config, [a, b], name="Hero"), "the second move")
    Path(config.stl_out_path).rename(tmp_path / "away")

    assert merge.settle(conn, config) == [] and len(_records(config)) == 1

    (tmp_path / "away").rename(config.stl_out_path)
    assert len(merge.settle(conn, config)) == 1
    assert [pack["display_name"] for pack in library_db.list_packs(conn)] == ["Hero"]


def test_a_merge_done_or_refused_leaves_nothing_written_down(conn, config, monkeypatch):
    a, _ = _seed(conn, config, "Hero A")
    b, _ = _seed(conn, config, "Hero B")

    def full(*_args):
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as patched:
        patched.setattr(library_moves, "move", full)
        with pytest.raises(merge.MergeRefused, match="could not move “Hero A”"):
            merge.apply_merge(conn, config, _plan(conn, config, [a, b], name="Hero"), merged_by=None)
    assert _records(config) == []

    merge.apply_merge(conn, config, _plan(conn, config, [a, b], name="Hero"), merged_by=None)
    assert _records(config) == []
