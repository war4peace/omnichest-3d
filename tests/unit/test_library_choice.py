"""Where a new pack goes.

The rule (planning/library_choice.py) from real pre-check plans over two
scratch libraries, the choice files that keep a pick, the Library cell and
its routes, the free-space guard per library, and a run that files into
the second library.
"""

from __future__ import annotations

import re
import zipfile
from collections import namedtuple
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_freespace import _single_archive_unit
from tests.unit.test_library_walks import _config, _pack
from tests.unit.test_library_writers import _conn, _for_runs, _read_only
from tests.unit.test_webui_admin_pipeline import _extract_csrf, _login_as_admin, _trigger, _wait_for_job
from omnichest3d import library_db, library_folders
from omnichest3d.execution import content_index
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.runner import run_batch
from omnichest3d.planning import (
    freespace,
    library_choice,
    overlap_choices,
    pack_categories,
    pack_libraries,
    pack_sets,
)
from omnichest3d.planning.dryrun import run_dry_run
from omnichest3d.planning.freespace import SequentialFreeSpaceGuard
from omnichest3d.report.models import LibraryOption, NeedsAttentionReason, PrecheckLibraries, UnitOutcome
from omnichest3d.report.render import render_dry_run_html
from omnichest3d.webui.app import create_app

STL_LIB, MODELS = 1, 2


def _zip(path, name: str) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(f"{name}.stl", b"solid " + name.encode() * 40)


def _libraries(tmp_path):
    """stl_lib holds Shared/Elf; Models holds Shared/Orc, Fantasy/Dragon
    and Miniatures/Goblin - adopted and indexed, so intake is open."""
    config = _for_runs(_config(tmp_path))
    _pack(tmp_path / "stl_lib", "Shared", "Elf")
    _pack(tmp_path / "Models", "Shared", "Orc")
    _pack(tmp_path / "Models", "Fantasy", "Dragon")
    _pack(tmp_path / "Models", "Miniatures", "Goblin")
    reconcile_library(config)
    content_index.index_library(config)
    return config


def _download(config, name: str, *, category: str | None = None, library: int | None = None) -> str:
    """A new archive in stl_dl, with a category and a library chosen for
    it as the pre-check's boxes would; its unit_id."""
    _zip(config.stl_dl_path / f"{name}.zip", name)
    (up,) = [up for up in run_dry_run(config).unit_plans if up.unit.display_name == name]
    unit_id = up.unit.unit_id
    if category:
        pack_categories.set_for(config.config_path, unit_id=unit_id, category=category, source_name=name)
    if library:
        pack_libraries.set_for(config.config_path, unit_id=unit_id, library=library, source_name=name)
    return unit_id


def _plan(config, name: str):
    return next(up for up in run_dry_run(config).unit_plans if up.unit.display_name == name)


# --- the rule, row by row ---


def test_a_category_in_exactly_one_writable_library_goes_there_until_another_is_chosen(tmp_path):
    config = _libraries(tmp_path)
    _download(config, "Wyrm", category="Fantasy")

    plan = _plan(config, "Wyrm")

    assert (plan.library.id, plan.library.chosen) == (MODELS, False)
    assert plan.destination.stl_out_path == tmp_path / "Models" / "Fantasy" / "Wyrm"


@pytest.mark.parametrize(
    ("category", "note"),
    [
        (None, ""),  # _UNSORTED: no category
        ("Robots", ""),  # a new one
        # In two libraries: the select lists them, and nothing is said
        # under it.
        ("Shared", ""),
    ],
)
def test_no_category_a_new_one_or_one_in_two_libraries_is_the_default_offered_as_a_choice(
    tmp_path, category, note
):
    config = _libraries(tmp_path)
    _download(config, "Wyrm", category=category)

    plan = _plan(config, "Wyrm")

    assert (plan.library.id, plan.library.chosen) == (STL_LIB, False)
    assert plan.library.note == note
    assert plan.destination.stl_out_path == tmp_path / "stl_lib" / (category or "_UNSORTED") / "Wyrm"


def test_a_category_only_in_a_read_only_library_goes_to_the_default_and_says_why(tmp_path, monkeypatch):
    config = _libraries(tmp_path)
    _download(config, "Wyrm", category="Miniatures")
    _read_only(monkeypatch, tmp_path / "Models")

    plan = _plan(config, "Wyrm")

    assert plan.library.id == STL_LIB
    assert plan.library.note == "Miniatures is in “Models”, which is read-only"
    assert plan.outcome is UnitOutcome.PLANNED
    assert plan.destination.stl_out_path == tmp_path / "stl_lib" / "Miniatures" / "Wyrm"


def test_a_saved_choice_is_honoured(tmp_path):
    config = _libraries(tmp_path)
    _download(config, "Wyrm", library=MODELS)

    plan = _plan(config, "Wyrm")

    assert (plan.library.id, plan.library.chosen) == (MODELS, True)
    assert plan.destination.stl_out_path == tmp_path / "Models" / "_UNSORTED" / "Wyrm"


def test_a_library_chosen_for_a_category_it_does_not_hold_is_honoured(tmp_path):
    """A category the destination library lacks is created there.
    Fantasy is only in Models."""
    config = _libraries(tmp_path)
    _download(config, "Wyrm", category="Fantasy", library=STL_LIB)

    plan = _plan(config, "Wyrm")

    assert (plan.library.id, plan.library.chosen, plan.library.note) == (STL_LIB, True, "")
    assert plan.outcome is UnitOutcome.PLANNED
    assert plan.destination.stl_out_path == tmp_path / "stl_lib" / "Fantasy" / "Wyrm"


def test_a_choice_naming_a_library_that_was_removed_is_dropped(tmp_path):
    config = _libraries(tmp_path)
    unit_id = _download(config, "Wyrm", library=MODELS)
    alone = _for_runs(_config(tmp_path, "stl_lib"))
    conn = _conn(alone)
    try:
        library_folders.sync(conn, alone)  # Models leaves the variable: set aside
    finally:
        conn.close()

    plan = _plan(alone, "Wyrm")

    assert (plan.library.id, plan.library.chosen) == (STL_LIB, False)
    assert pack_libraries.load(config.config_path, {STL_LIB}) == {}
    assert pack_libraries.load(config.config_path) == {unit_id: MODELS}


def test_a_chosen_library_that_cannot_be_written_now_holds_the_pack_rather_than_filing_it_elsewhere(
    tmp_path, monkeypatch
):
    config = _libraries(tmp_path)
    _download(config, "Wyrm", library=MODELS)
    _read_only(monkeypatch, tmp_path / "Models")

    plan = _plan(config, "Wyrm")

    assert plan.outcome is UnitOutcome.NEEDS_ATTENTION
    assert plan.needs_attention_reasons == [NeedsAttentionReason.LIBRARY_NOT_WRITABLE]
    assert (
        "“Models” is read-only (the share is mounted read-only), so no new pack can be filed into it." in plan.notes
    )
    assert plan.space_estimate is None


def test_the_rule_as_a_function():
    stl_lib = LibraryOption(1, "stl_lib", Path("/a"))
    models = LibraryOption(2, "Models", Path("/b"), refusal="Models is not there.", state="not there")
    libraries = PrecheckLibraries(
        every=(stl_lib, models), default_id=2, categories={1: frozenset({"Cats"}), 2: frozenset({"Dogs"})}
    )

    # The default cannot be written, so the first that can stands in.
    assert library_choice.library_for(None, None, libraries).id == 1
    cats = library_choice.library_for("Cats", None, libraries)
    assert (cats.id, cats.chosen) == (1, False)
    assert library_choice.library_for("Dogs", None, libraries).note == "Dogs is in “Models”, which is not there"
    assert not libraries.several


# --- the choice files ---


def test_choosing_the_default_stores_nothing(tmp_path):
    pack_libraries.set_for(tmp_path, unit_id="u", library=2, source_name="Wyrm.zip")
    assert pack_libraries.load(tmp_path) == {"u": 2}

    pack_libraries.set_for(tmp_path, unit_id="u", library=None, source_name="Wyrm.zip")

    assert pack_libraries.load(tmp_path) == {}


def test_a_pack_sets_library_is_renamed_with_the_set_and_goes_with_its_last_member(tmp_path):
    for unit_id in ("a", "b"):
        pack_sets.set_for(tmp_path, unit_id=unit_id, name="Skelator", source_name=f"{unit_id}.zip")
    pack_sets.set_library(tmp_path, name="Skelator", library=2)

    pack_sets.rename(tmp_path, "Skelator", "Skellion")

    assert pack_sets.libraries(tmp_path) == {"Skellion": 2}
    pack_sets.forget(tmp_path, ["a", "b"])
    assert pack_sets.libraries(tmp_path) == {}


# --- the Library column ---


def test_with_one_writable_library_there_is_no_library_column(tmp_path, monkeypatch):
    config = _libraries(tmp_path)
    _download(config, "Wyrm")
    _read_only(monkeypatch, tmp_path / "Models")

    html = render_dry_run_html(run_dry_run(config), editable=True, csrf_token="t")

    assert "<th>Library</th>" not in html
    assert "library-cell" not in html


def test_with_two_the_column_offers_the_writable_libraries_with_the_default_selected(tmp_path):
    config = _libraries(tmp_path)
    unsorted = _download(config, "Wyrm")
    decided = _download(config, "Basilisk", category="Fantasy")

    html = render_dry_run_html(run_dry_run(config), editable=True, csrf_token="t")

    assert "<th>Category</th><th>Library</th><th>Tech</th><th>Tags</th>" in html
    cell = re.search(rf'id="library-cell-{unsorted}".*?</div>', html).group(0)
    assert '<option value="1" selected>stl_lib</option><option value="2">Models</option>' in cell
    # Fantasy is only in Models: selected there, and any other can be picked.
    decided_cell = re.search(rf'id="library-cell-{decided}".*?</div>', html).group(0)
    assert '<option value="1">stl_lib</option><option value="2" selected>Models</option>' in decided_cell
    assert "is-chosen" not in decided_cell


# --- the routes ---


@pytest.fixture
def client(tmp_path):
    config = _libraries(tmp_path)
    with TestClient(create_app(config)) as c:
        c.config = config
        yield c


def _precheck(client):
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _trigger(client, "precheck", csrf)
    job = _wait_for_job(client)
    assert job.status == "succeeded", job.summary
    return csrf, {up.unit.display_name: up for up in job.payload.unit_plans}


def _post(client, url, data, csrf):
    return client.post(url, data={"csrf_token": csrf, **data}, headers={"HX-Request": "true"})


def test_a_library_chosen_in_the_cell_is_stored_and_moves_the_destination(client):
    _zip(client.config.stl_dl_path / "Wyrm.zip", "Wyrm")
    csrf, plans = _precheck(client)
    unit_id = plans["Wyrm"].unit.unit_id

    resp = _post(client, f"/admin/import/units/{unit_id}/library", {"library": "2"}, csrf)

    assert resp.status_code == 200
    assert '<option value="2" selected>Models</option>' in resp.text and "is-chosen" in resp.text
    assert f'id="name-cell-{unit_id}" hx-swap-oob="true"' in resp.text
    assert pack_libraries.load(client.config.config_path) == {unit_id: MODELS}
    plan = next(up for up in _wait_for_job(client).payload.unit_plans if up.unit.unit_id == unit_id)
    assert plan.destination.stl_out_path == client.config.stl_out_path.parent / "Models" / "_UNSORTED" / "Wyrm"

    _post(client, f"/admin/import/units/{unit_id}/library", {"library": "1"}, csrf)
    assert pack_libraries.load(client.config.config_path) == {}


def test_a_library_the_cell_does_not_offer_is_refused(client, monkeypatch):
    _zip(client.config.stl_dl_path / "Wyrm.zip", "Wyrm")
    csrf, plans = _precheck(client)

    resp = _post(client, f"/admin/import/units/{plans['Wyrm'].unit.unit_id}/library", {"library": "9"}, csrf)

    assert resp.status_code == 400
    assert pack_libraries.load(client.config.config_path) == {}


def test_a_category_save_redraws_the_library_cell(client):
    _zip(client.config.stl_dl_path / "Wyrm.zip", "Wyrm")
    csrf, plans = _precheck(client)
    unit_id = plans["Wyrm"].unit.unit_id

    resp = _post(client, f"/admin/import/units/{unit_id}/category", {"category": "Fantasy"}, csrf)

    oob = re.search(rf'id="library-cell-{unit_id}" hx-swap-oob="true">.*?</div>', resp.text)
    assert oob is not None and '<option value="2" selected>Models</option>' in oob.group(0)


def test_a_library_that_does_not_hold_the_category_can_be_chosen_in_the_cell(client):
    unit_id = _download(client.config, "Wyrm", category="Fantasy")
    csrf, plans = _precheck(client)
    assert plans["Wyrm"].library.id == MODELS

    resp = _post(client, f"/admin/import/units/{unit_id}/library", {"library": "1"}, csrf)

    assert resp.status_code == 200
    assert '<option value="1" selected>stl_lib</option>' in resp.text and "is-chosen" in resp.text
    assert pack_libraries.load(client.config.config_path) == {unit_id: STL_LIB}
    plan = next(up for up in _wait_for_job(client).payload.unit_plans if up.unit.unit_id == unit_id)
    assert plan.destination.stl_out_path == client.config.stl_out_path.parent / "stl_lib" / "Fantasy" / "Wyrm"

    # Models again is the library the category picks: the choice goes.
    _post(client, f"/admin/import/units/{unit_id}/library", {"library": "2"}, csrf)
    assert pack_libraries.load(client.config.config_path) == {}


def test_a_row_held_for_its_library_is_let_go_from_its_action_cell(client, monkeypatch):
    unit_id = _download(client.config, "Wyrm", library=MODELS)
    _read_only(monkeypatch, client.config.stl_out_path.parent / "Models")
    csrf, plans = _precheck(client)
    assert plans["Wyrm"].needs_attention_reasons == [NeedsAttentionReason.LIBRARY_NOT_WRITABLE]
    page = client.get("/admin/import").text
    assert '<option value="2" selected disabled>Models (read-only)</option><option value="1">stl_lib</option>' in page

    resp = _post(client, f"/admin/import/units/{unit_id}/library", {"library": "1"}, csrf)

    assert "The run files it in “stl_lib”." in resp.text
    plan = next(up for up in _wait_for_job(client).payload.unit_plans if up.unit.unit_id == unit_id)
    assert plan.outcome is UnitOutcome.PLANNED and plan.needs_attention_reasons == []
    assert plan.destination.stl_out_path == client.config.stl_out_path / "_UNSORTED" / "Wyrm"
    assert pack_libraries.load(client.config.config_path) == {}


def test_a_pack_sets_library_is_chosen_on_its_row_and_moves_every_archive(client):
    for name in ("Prone", "Standing"):
        _zip(client.config.stl_dl_path / f"{name}.zip", name)
    csrf, plans = _precheck(client)
    for name in ("Prone", "Standing"):
        _post(client, f"/admin/import/units/{plans[name].unit.unit_id}/pack-set", {"pack_set": "Guards"}, csrf)

    resp = _post(client, "/admin/import/pack-sets/library", {"set_name": "Guards", "library": "2"}, csrf)

    assert resp.status_code == 200 and '<option value="2" selected>Models</option>' in resp.text
    assert pack_sets.libraries(client.config.config_path) == {"Guards": MODELS}
    report = _wait_for_job(client).payload
    (guards,) = report.pack_sets
    assert guards.destination == client.config.stl_out_path.parent / "Models" / "_UNSORTED" / "Guards"
    for up in report.unit_plans:
        assert up.destination.stl_out_path.parent == client.config.stl_out_path.parent / "Models" / "_UNSORTED"


def test_a_set_held_for_its_library_is_let_go_on_its_own_row(client, monkeypatch):
    # Found on the scratch server: with the set's library read-only only
    # one library is left, so there was no Library column, and the
    # archives' rows say "with its pack set" - nothing could release it.
    for name in ("Prone", "Standing"):
        unit_id = _download(client.config, name)
        pack_sets.set_for(client.config.config_path, unit_id=unit_id, name="Guards", source_name=name)
    pack_sets.set_library(client.config.config_path, name="Guards", library=MODELS)
    _read_only(monkeypatch, client.config.stl_out_path.parent / "Models")
    csrf, plans = _precheck(client)
    assert plans["Prone"].needs_attention_reasons == [NeedsAttentionReason.LIBRARY_NOT_WRITABLE]
    page = client.get("/admin/import").text
    # The sets table has the column, on the Planned tables' grid, which
    # has it too.
    sets = page.split('id="pack-sets"', 1)[1]
    assert "<th>Category</th><th>Library</th><th>Tech</th><th>Tags</th><th>Pack set</th>" in sets
    assert 'action="/admin/import/pack-sets/library"' in sets

    resp = _post(client, "/admin/import/pack-sets/library", {"set_name": "Guards", "library": "1"}, csrf)

    assert "Ready: the run will build this pack" in resp.text
    assert pack_sets.libraries(client.config.config_path) == {}
    report = _wait_for_job(client).payload
    assert report.pack_sets[0].ready
    for name in ("Prone", "Standing"):
        up = next(up for up in report.unit_plans if up.unit.display_name == name)
        assert NeedsAttentionReason.LIBRARY_NOT_WRITABLE not in up.needs_attention_reasons
        assert up.destination.stl_out_path.parent == client.config.stl_out_path / "_UNSORTED"


def test_adding_to_a_pack_in_a_read_only_library_is_refused_in_its_cell(client, monkeypatch):
    dragon = client.config.stl_out_path.parent / "Models" / "Fantasy" / "Dragon"
    with zipfile.ZipFile(client.config.stl_dl_path / "Dragon v2.zip", "w") as zf:
        zf.writestr("Dragon.stl", (dragon / "Dragon.stl").read_bytes())
        zf.writestr("Tail.stl", b"solid tail " * 40)
    _read_only(monkeypatch, client.config.stl_out_path.parent / "Models")
    csrf, plans = _precheck(client)
    unit_id = plans["Dragon v2"].unit.unit_id

    resp = _post(client, f"/admin/import/units/{unit_id}/overlap", {"choice": "add"}, csrf)

    assert "“Models” is read-only, so nothing can be added to “Dragon”" in resp.text
    assert overlap_choices.load(client.config.config_path) == {}


# --- the free-space guard, per library ---

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


def test_the_free_space_guard_counts_each_library_on_its_own_and_names_it(tmp_path, monkeypatch):
    gb = 1024**3
    free = {tmp_path / "tmp": 1000 * gb, tmp_path / "a": 120 * gb, tmp_path / "b": 1000 * gb}
    asked = []

    def usage(path):
        asked.append(path)
        return _DiskUsage(0, 0, free[path])

    monkeypatch.setattr(freespace.shutil, "disk_usage", usage)
    guard = SequentialFreeSpaceGuard(tmp_path / "tmp", floor_gb=50.0, safety_margin=1.0)
    a, b = LibraryOption(1, "stl_lib", tmp_path / "a"), LibraryOption(2, "Models", tmp_path / "b")
    assert asked == [tmp_path / "tmp"]  # a library no unit goes to is never asked

    # 20 GB of zip is 30.4 GB unpacked; stl_lib has 70 GB above the floor.
    def unit():
        return _single_archive_unit("zip", 20 * gb)

    first = guard.check(unit(), a)
    in_b = guard.check(unit(), b)
    second = guard.check(unit(), a)
    third = guard.check(unit(), a)

    assert first.sufficient and in_b.sufficient and second.sufficient and not third.sufficient
    assert in_b.stl_out_headroom_bytes == 950 * gb  # Models' own, untouched by stl_lib's
    assert second.stl_out_headroom_bytes == 70 * gb - first.estimated_extracted_bytes
    assert (third.library_label, third.short_shares) == ("stl_lib", ("stl_out",))
    assert asked == [tmp_path / "tmp", tmp_path / "a", tmp_path / "b"]  # each once


def test_the_pre_checks_note_names_the_library_that_is_short(tmp_path, monkeypatch):
    config = _libraries(tmp_path)
    _download(config, "Wyrm", library=MODELS)

    def usage(path):
        room = 1024**4 if "Models" not in str(path) else 10  # _for_runs has no floor
        return _DiskUsage(room, 0, room)

    monkeypatch.setattr(freespace.shutil, "disk_usage", usage)
    plan = _plan(config, "Wyrm")

    assert plan.needs_attention_reasons == [NeedsAttentionReason.INSUFFICIENT_FREE_SPACE]
    assert any(note.startswith("This download needs") and "“Models” has" in note for note in plan.notes)


# --- the run ---


def test_a_run_files_into_the_chosen_library_and_forgets_the_choice(tmp_path):
    config = _libraries(tmp_path)
    _download(config, "Wyrm", category="Robots", library=MODELS)

    report = run_batch(config)

    (result,) = report.results
    assert result.outcome.value == "extracted", result.error_detail
    pack = tmp_path / "Models" / "Robots" / "Wyrm"
    assert (pack / "Wyrm.stl").is_file()
    conn = _conn(config)
    try:
        row = library_db.find_pack_by_stl_out_path(conn, str(pack))
    finally:
        conn.close()
    assert (row["folder_id"], row["category"]) == (MODELS, "Robots")
    assert pack_libraries.load(config.config_path) == {}


def test_a_run_creates_the_category_in_the_library_chosen_for_it(tmp_path):
    """Fantasy is only in Models; stl_lib is chosen, so the run makes
    stl_lib/Fantasy and files the pack there, and Fantasy is in both."""
    config = _libraries(tmp_path)
    _download(config, "Wyrm", category="Fantasy", library=STL_LIB)
    assert not (tmp_path / "stl_lib" / "Fantasy").exists()

    report = run_batch(config)

    (result,) = report.results
    assert result.outcome.value == "extracted", result.error_detail
    pack = tmp_path / "stl_lib" / "Fantasy" / "Wyrm"
    assert (pack / "Wyrm.stl").is_file()
    assert sorted(p.name for p in (tmp_path / "Models" / "Fantasy").iterdir()) == ["Dragon"]
    conn = _conn(config)
    try:
        row = library_db.find_pack_by_stl_out_path(conn, str(pack))
        by_library = library_db.categories_by_library_folder(conn)
    finally:
        conn.close()
    assert (row["folder_id"], row["category"]) == (STL_LIB, "Fantasy")
    assert "Fantasy" in by_library[STL_LIB] and "Fantasy" in by_library[MODELS]
    assert pack_libraries.load(config.config_path) == {}


@pytest.mark.parametrize(
    ("category", "library", "root"),
    [
        ("Sentries", MODELS, "Models"),  # a new category
        ("Fantasy", STL_LIB, "stl_lib"),  # one only Models holds
    ],
)
def test_a_pack_set_is_built_in_its_library(tmp_path, category, library, root):
    config = _libraries(tmp_path)
    for name in ("Prone", "Standing"):
        unit_id = _download(config, name)
        pack_sets.set_for(config.config_path, unit_id=unit_id, name="Guards", source_name=name)
    pack_sets.set_category(config.config_path, name="Guards", category=category)
    pack_sets.set_library(config.config_path, name="Guards", library=library)

    report = run_batch(config)

    (formed,) = report.pack_sets
    assert formed.formed, formed.detail
    pack = tmp_path / root / category / "Guards"
    assert sorted(p.name for p in pack.iterdir() if p.is_dir()) == ["Prone", "Standing"]
    conn = _conn(config)
    try:
        assert library_db.find_pack_by_stl_out_path(conn, str(pack))["folder_id"] == library
    finally:
        conn.close()


def test_with_no_library_at_all_the_pre_check_offers_none(tmp_path):
    """A fresh container names none; intake is refused before a
    pre-check runs, and what it finds is nothing to choose, rather than
    an error."""
    import dataclasses

    from omnichest3d.planning import library_choice

    config = dataclasses.replace(_config(tmp_path), stl_out_path=None, other_library_paths=())
    assert library_choice.found(None, config) == PrecheckLibraries(every=())
    conn = _conn(config)
    try:
        library_folders.sync(conn, config)
        found = library_choice.found(conn, config)
    finally:
        conn.close()
    assert (found.every, found.default_id) == ((), None)
