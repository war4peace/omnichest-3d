"""Choosing a pack's name on the list of pack renames.

The New name column "should be editable and saved as the correct choice,
if changed, when that field loses focus", as the pre-check's Pack name
is; a name another pack has makes its box light-orange, and "If they
ignore it, the pack is not renamed"; and "Any manual pack rename is the
source of truth" - a name typed on the list, given on the pack's page or
put back by Revert is the one the renaming keeps, whatever the switches
say.
"""

from __future__ import annotations

import shutil

import pytest

from tests.unit.test_import_review import _login
from tests.unit.test_library_walks import _config
from tests.unit.test_library_writers import _conn
from tests.unit.test_pack_names_step import MODELS, _flat, _names_client, _names_config, _switch, _to_names
from tests.unit.test_pack_renaming_job import _models_root, _pack, _rename
from tests.unit.test_webui_import import _csrf
from omnichest3d import library_db, library_folders
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.naming.marketing_strings import load_default
from omnichest3d.planning import pack_renames
from omnichest3d.planning.pack_renames import DEFAULT_RULES, PackFolder, work_out
from tests.said import said_by


@pytest.fixture
def config(tmp_path):
    return _names_config(tmp_path)


@pytest.fixture
def client(config):
    yield from _names_client(config)


LIST = f"/admin/libraries/{MODELS}/names/list"


def _choose(client, name: str, value: str = "", *, reset: bool = False):
    """`value` typed into the box of the pack now called `name`, and the
    box left: what htmx posts."""
    pack_id = _pack(client.config, name)["id"]
    data = {"csrf_token": _csrf(client.get(LIST).text), "new_name": value}
    if reset:
        data["reset"] = "1"
    r = client.post(f"/admin/libraries/{MODELS}/names/packs/{pack_id}", data=data, headers={"HX-Request": "true"})
    assert r.status_code == 200
    return pack_id, _flat(r.text)


def _chosen(client, pack_id: int):
    conn = _conn(client.config)
    try:
        return conn.execute("SELECT chosen_name FROM packs WHERE id = ?", (pack_id,)).fetchone()[0]
    finally:
        conn.close()


def _box(text: str, pack_id: int) -> str:
    """The box of `pack_id` as `text` draws it: its <input> tag."""
    start = text.index(f'id="names-input-{pack_id}"')
    return text[text.rindex("<input", 0, start) : text.index(">", start) + 1]


# --- a name typed ---


def test_a_name_typed_is_saved_as_the_box_is_left_and_its_row_redrawn(client):
    _to_names(client)

    pack_id, answer = _choose(client, "Isaac_Curtis", "Isaac Curtis Dead Space")

    assert _chosen(client, pack_id) == "Isaac Curtis Dead Space"
    box = _box(answer, pack_id)
    assert 'value="Isaac Curtis Dead Space"' in box and "is-chosen" in box and "is-taken" not in box
    assert 'title="Back to the name the rules give"' in answer
    # The rest of its row and the counts, out of band.
    old = (
        f'<div id="names-old-{pack_id}" hx-swap-oob="true">'
        f'<a href="/packs/{pack_id}" tabindex="-1">Isaac<del>_</del>Curtis</a>'
    )
    assert old in answer
    assert f'<div id="names-why-{pack_id}" hx-swap-oob="true">Chosen by hand.</div>' in answer
    assert 'id="names-list-summary" hx-swap-oob="true"> <strong>2 packs will be renamed.</strong>' in answer
    # And the page drawn again says the same.
    page = _flat(client.get(LIST).text)
    assert "is-chosen" in _box(page, pack_id) and "Chosen by hand." in page


def test_the_renaming_renames_a_pack_to_the_name_chosen_for_it(client):
    _to_names(client)
    pack_id, _ = _choose(client, "Isaac_Curtis", "Isaac Curtis Dead Space")
    assert ">Rename 2 packs</button>" in client.get(f"/admin/libraries/add/{MODELS}").text

    _rename(client)

    pack = _pack(client.config, "Isaac Curtis Dead Space")
    assert pack["id"] == pack_id and pack["original_name"] == "Isaac_Curtis"
    assert pack["chosen_name"] == "Isaac Curtis Dead Space"
    assert (_models_root(client.config) / "Gambrel" / "Isaac Curtis Dead Space").is_dir()


def test_a_taken_name_turns_its_box_orange_and_the_pack_keeps_its_name(client):
    _to_names(client)

    pack_id, answer = _choose(client, "CHRISTMAS SNOWBALLS", "botanicum miniatures - agony and temptation")

    assert _chosen(client, pack_id) == "botanicum miniatures - agony and temptation"
    box = _box(answer, pack_id)
    assert "is-taken" in box and "is-chosen" in box
    # Typed in other capitals than the pack holding it.
    assert (
        'title="Another pack in its category has this name in other capitals: '
        "Botanicum Miniatures - Agony and Temptation. "
        "Copied or unzipped onto a Windows disk, two folders whose names differ only in capitals become one. "
        'This pack keeps its name."'
    ) in box
    assert "Keeps its name: <span" in answer and ">another pack has it in other capitals</span>," in answer
    assert "<strong>1 pack will be renamed.</strong> 2 keep their names: another pack has the new name." in answer

    _rename(client)

    assert _pack(client.config, "CHRISTMAS SNOWBALLS")["id"] == pack_id
    assert _chosen(client, pack_id) == "botanicum miniatures - agony and temptation"


def test_a_typed_name_yields_to_the_rules_and_two_typed_alike_both_keep_theirs(client):
    _to_names(client)
    isaac = _pack(client.config, "Isaac_Curtis")["id"]

    # The name the rules give Isaac_Curtis: Isaac_Curtis keeps it.
    knight, answer = _choose(client, "Hollow Kettle (2)", "Isaac Curtis")
    assert "is-taken" in _box(answer, knight)
    assert f'id="names-cell-{isaac}"' not in answer

    # Two names typed alike, without case: both keep their names, and
    # the first one's box turns orange with the second's answer.
    _choose(client, "Isaac_Curtis", "Gambrel Pack")
    _, answer = _choose(client, "Hollow Kettle (2)", "gambrel pack")

    assert "is-taken" in _box(answer, knight)
    assert f'<div class="name-cell-wrap" id="names-cell-{isaac}" hx-swap-oob="true">' in answer
    assert "is-taken" in _box(answer, isaac)


def test_an_empty_box_or_its_reset_leaves_the_pack_to_the_rules(client):
    _to_names(client)
    pack_id, _ = _choose(client, "Isaac_Curtis", "Isaac Curtis Dead Space")

    _, answer = _choose(client, "Isaac_Curtis", reset=True)

    assert _chosen(client, pack_id) is None
    box = _box(answer, pack_id)
    assert 'value="Isaac Curtis"' in box and "is-chosen" not in box
    assert "Back to the name the rules give" not in answer
    assert "Turn underscores and plus signs into spaces" in answer

    _choose(client, "Isaac_Curtis", "Isaac Curtis Dead Space")
    _choose(client, "Isaac_Curtis", "   ")
    assert _chosen(client, pack_id) is None


@pytest.mark.parametrize(
    ("typed", "said"),
    [
        (".Isaac", "A pack name cannot start with a dot"),
        ("Isaac.", "A pack name cannot end in a dot"),
        ("Isaac/Curtis", "The pack name cannot contain a slash"),
    ],
)
def test_a_name_that_is_no_folder_name_is_refused_and_kept_in_the_box(client, typed, said):
    _to_names(client)

    pack_id, answer = _choose(client, "Isaac_Curtis", typed)

    assert _chosen(client, pack_id) is None
    box = _box(answer, pack_id)
    assert f'value="{typed}"' in box and "is-invalid" in box
    assert f'<p class="name-cell-error" role="alert">{said}' in answer


def test_the_rules_own_name_typed_is_no_choice(client):
    _to_names(client)

    pack_id, _ = _choose(client, "Isaac_Curtis", "  Isaac Curtis ")

    assert _chosen(client, pack_id) is None


def test_its_own_name_typed_back_keeps_it(client):
    """Marabina(86) proposed as Marabina, and its own name typed back -
    whatever is typed is the pack's name."""
    _to_names(client)

    pack_id, answer = _choose(client, "Isaac_Curtis", "Isaac_Curtis")

    assert _chosen(client, pack_id) == "Isaac_Curtis"
    assert f'<div id="names-why-{pack_id}" hx-swap-oob="true">Keeps the name chosen for it.</div>' in answer
    assert "<strong>1 pack will be renamed.</strong>" in answer and "1 keeps the name chosen for it." in answer
    assert ">Rename 1 pack</button>" in client.get(f"/admin/libraries/add/{MODELS}").text

    _rename(client)

    assert _pack(client.config, "Isaac_Curtis")["id"] == pack_id


def test_a_pack_name_is_refused_while_the_packs_are_renamed(client):
    """A running action disables its own settings. Rename renames by the
    rules and the names typed as they were when it started, so a name
    typed on the list meanwhile was stored and not used, and the list
    showed a name the renaming did not give. Every box is drawn disabled
    while it runs; a name, a switch or Skip posted from a page drawn
    before is not saved, and says so."""
    from tests.unit.test_import_review import _latest
    from tests.unit.test_import_wizard import _skip_names
    from omnichest3d.webui import library_lock

    _to_names(client)
    pack_id = _pack(client.config, "Isaac_Curtis")["id"]
    drawn_before = client.get(LIST).text
    lock = client.app.state.library_lock
    assert lock.take(library_lock.RENAME_PACKS, MODELS) is None
    try:
        page = _flat(client.get(LIST).text)
        named = client.post(
            f"/admin/libraries/{MODELS}/names/packs/{pack_id}",
            data={"csrf_token": _csrf(drawn_before), "new_name": "Isaac Curtis Dead Space"},
            headers={"HX-Request": "true"},
        )
        switched = _switch(client, "underscores", False, **{"HX-Request": "true"})
        skipped = _skip_names(client, MODELS)
    finally:
        lock.release(library_lock.RENAME_PACKS, MODELS)

    said = "The packs are being renamed: no rule or name can change until the renaming has finished."
    assert said in page and f'disabled title="{said}"' in _box(page, pack_id)
    assert named.status_code == 200 and f"Not saved. {said}" in named.text
    box = _box(_flat(named.text), pack_id)
    assert "disabled" in box and "Isaac Curtis Dead Space" not in box
    assert _chosen(client, pack_id) is None
    assert switched.status_code == 200 and f"Not saved. {said}" in switched.text
    conn = _conn(client.config)
    try:
        rules = pack_renames.rules_of(library_folders.folder(conn, MODELS))
    finally:
        conn.close()
    assert "underscores" in {rule.value for rule in rules}
    assert skipped.status_code == 303 and said_by(skipped).get("busy") == "import"
    assert _latest(client.config, MODELS)["names_answered_at"] is None
    # Once it has finished, the same name saves.
    _choose(client, "Isaac_Curtis", "Isaac Curtis Dead Space")
    assert _chosen(client, pack_id) == "Isaac Curtis Dead Space"


def test_a_switch_pressed_never_changes_a_chosen_name(client):
    _to_names(client)
    pack_id, _ = _choose(client, "CHRISTMAS SNOWBALLS", "CHRISTMAS_SNOWBALLS_2023")

    _switch(client, "underscores", False)
    _switch(client, "underscores", True)
    _switch(client, "shouted", True)

    assert 'value="CHRISTMAS_SNOWBALLS_2023"' in _box(client.get(LIST).text, pack_id)
    _rename(client)
    assert _pack(client.config, "CHRISTMAS_SNOWBALLS_2023")["id"] == pack_id


# --- a rename by hand anywhere is the name chosen ---


def test_a_rename_on_the_pack_page_is_the_name_chosen_for_it(client):
    _to_names(client)
    pack_id = _pack(client.config, "Isaac_Curtis")["id"]

    token = _csrf(client.get(f"/packs/{pack_id}/rename").text)
    client.post(f"/packs/{pack_id}/rename", data={"csrf_token": token, "new_name": "Isaac_C"})

    assert _chosen(client, pack_id) == "Isaac_C"
    # The rules would make it "Isaac C"; it keeps the name given it.
    assert "Keeps the name chosen for it." in _flat(client.get(LIST).text)
    assert ">Rename 1 pack</button>" in client.get(f"/admin/libraries/add/{MODELS}").text


def test_a_revert_is_the_name_chosen_and_a_second_renaming_leaves_it(client):
    _to_names(client)
    _rename(client)
    pack_id = _pack(client.config, "Isaac Curtis")["id"]

    token = _csrf(client.get(f"/packs/{pack_id}").text)
    client.post(f"/packs/{pack_id}/revert-name", data={"csrf_token": token})

    assert _chosen(client, pack_id) == "Isaac_Curtis"
    page = _flat(client.get(LIST).text)
    assert "<strong>No pack will be renamed.</strong>" in page and "1 keeps the name chosen for it." in page
    assert "Keeps the name chosen for it." in page


def test_a_folder_renamed_outside_the_tool_keeps_its_new_name(tmp_path):
    config = _config(tmp_path)
    gambrel = tmp_path / "Models" / "Gambrel"
    (gambrel / "Isaac_Curtis").mkdir(parents=True)
    (gambrel / "Isaac_Curtis" / "isaac.stl").write_bytes(b"solid isaac " * 40)
    reconcile_library(config)
    conn = _conn(config)
    try:
        pack_id = conn.execute("SELECT id FROM packs WHERE display_name = 'Isaac_Curtis'").fetchone()[0]
    finally:
        conn.close()
    shutil.move(gambrel / "Isaac_Curtis", gambrel / "Isaac_Curtis_DS")

    reconcile_library(config)

    conn = _conn(config)
    try:
        row = conn.execute("SELECT display_name, chosen_name FROM packs WHERE id = ?", (pack_id,)).fetchone()
        library = library_folders.folder(conn, conn.execute(
            "SELECT folder_id FROM packs WHERE id = ?", (pack_id,)
        ).fetchone()[0])
        names = pack_renames.library_names(conn, library, load_default())
    finally:
        conn.close()
    assert tuple(row) == ("Isaac_Curtis_DS", "Isaac_Curtis_DS")
    assert names.renames.renames == () and [r.pack_id for r in names.renames.held] == [pack_id]


# --- what the rules count, and who may choose ---


def test_each_rules_own_count_is_the_rules_alone_whatever_was_chosen(client):
    _to_names(client)
    before = client.get(f"/admin/libraries/{MODELS}/names").text
    _choose(client, "Isaac_Curtis", "Isaac_Curtis")

    after = client.get(f"/admin/libraries/{MODELS}/names").text

    def counts(page):
        return [line for line in page.splitlines() if 'class="num"' in line]

    assert counts(after) == counts(before)


def test_viewers_cannot_choose_a_name(client):
    _to_names(client)
    pack_id = _pack(client.config, "Isaac_Curtis")["id"]
    client.post("/logout", data={"csrf_token": _csrf(client.get("/packs").text)})
    _login(client, "guest")

    r = client.post(
        f"/admin/libraries/{MODELS}/names/packs/{pack_id}",
        data={"csrf_token": _csrf(client.get("/packs").text), "new_name": "Mine"},
        follow_redirects=False,
    )

    assert r.status_code not in (200, 303)
    assert _chosen(client, pack_id) is None


# --- the planning, alone ---


ROOT = "/mnt/Models"


def _folder(pack_id: int, category: str, name: str, chosen: str | None = None) -> PackFolder:
    return PackFolder(pack_id=pack_id, category=category, path=f"{ROOT}/{category}/{name}", chosen=chosen)


def test_work_out_renames_to_a_chosen_name_and_holds_one_chosen_as_it_is():
    packs = [
        _folder(1, "Gambrel", "Isaac_Curtis", chosen="Isaac Curtis DS"),
        _folder(2, "Gambrel", "Marabina(86)", chosen="Marabina(86)"),
        _folder(3, "Gambrel", "Plain Name", chosen="Plain Name"),
        _folder(4, "Gambrel", "Lady_Derby"),
    ]

    result = work_out(packs, load_default(), DEFAULT_RULES)

    assert [(r.pack_id, r.new_name, r.rules, r.chosen) for r in result.renames] == [
        (4, "Lady Derby", (pack_renames.NameRule.UNDERSCORES,), False),
        (1, "Isaac Curtis DS", (), True),
    ]
    # Marabina(86) the rules would rename, Plain Name they would not.
    assert [r.pack_id for r in result.held] == [2]


def test_a_chosen_name_taken_now_or_by_the_rules_keeps_its_pack_and_only_it():
    packs = [
        _folder(1, "Gambrel", "Lady_Derby"),
        _folder(2, "Gambrel", "Lady+Derby 2", chosen="lady derby"),
        _folder(3, "Gambrel", "Hollow Kettle"),
        _folder(4, "Gambrel", "Knight", chosen="HOLLOW KETTLE"),
    ]

    result = work_out(packs, load_default(), DEFAULT_RULES)

    assert [r.pack_id for r in result.renames] == [1]
    assert {clash.rename.pack_id: clash.holders for clash in result.clashes} == {
        2: ((1, "Lady_Derby"),),
        4: ((3, "Hollow Kettle"),),
    }


def test_a_chosen_name_changing_only_capitals_beside_its_own_pair_is_made():
    """Typed: the pair is there already. Its twin's very name is not."""
    packs = [_folder(1, "_UNSORTED", "MINIATURES", chosen="Miniatures"), _folder(2, "_UNSORTED", "miniatures")]
    assert [r.new_name for r in work_out(packs, load_default(), DEFAULT_RULES).renames] == ["Miniatures"]

    packs[0] = _folder(1, "_UNSORTED", "MINIATURES", chosen="miniatures")
    result = work_out(packs, load_default(), DEFAULT_RULES)
    assert result.renames == () and [c.holders for c in result.clashes] == [((2, "miniatures"),)]


def test_a_kept_name_says_how_each_other_pack_stops_it():
    """`MINIATURES` must not be said to be kept because another pack has
    `Miniatures` when `miniatures` has it in other capitals."""
    from types import SimpleNamespace

    from omnichest3d.webui.templating import templates

    rows = templates.env.get_template("partials/names_list_rows.html").module
    row = pack_renames.ListedRename(
        pack_id=1,
        category="_UNSORTED",
        old_name="Spider_Suit",
        old=(("Spider_Suit", False),),
        value="Spider Suit",
        rules=(),
        chosen=False,
        state=pack_renames.TAKEN,
        holders=((3, "spider suit"), (4, "Spider Suit"), (2, "Spider+Suit")),
    )

    why = _flat(str(rows.why_cell(row, {})))
    assert (
        'Keeps its name: another pack has it, <a href="/packs/4" class="names-list-holder">Spider Suit</a>; '
        '<span class="names-list-help" title="Copied or unzipped onto a Windows disk, two folders whose names '
        'differ only in capitals become one.">another pack has it in other capitals</span>, '
        '<a href="/packs/3" class="names-list-holder">spider suit</a>; '
        'it is the new name of another pack too, <a href="/packs/2" class="names-list-holder">Spider+Suit</a>.'
    ) in why
    box = _flat(str(rows.name_cell(SimpleNamespace(id=MODELS), row, "token")))
    assert (
        'title="Another pack in its category has this name: Spider Suit. '
        "Another pack in its category has this name in other capitals: spider suit. "
        "Copied or unzipped onto a Windows disk, two folders whose names differ only in capitals become one. "
        'It is the new name of another pack in its category too: Spider+Suit. This pack keeps its name."'
    ) in box


# --- the schema ---


def test_a_database_at_schema_48_gains_the_chosen_name(tmp_path):
    config = _config(tmp_path)
    conn = _conn(config)
    try:
        library_folders.sync(conn, config)
        conn.execute("DROP INDEX IF EXISTS idx_packs_chosen_name")
        conn.execute("ALTER TABLE packs DROP COLUMN chosen_name")
        conn.execute("PRAGMA user_version = 48")
        conn.commit()
        library_db.initialize_schema(conn)
        columns = [row[1] for row in conn.execute("PRAGMA table_info(packs)")]
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(packs)")}
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()

    assert version == library_db._SCHEMA_VERSION >= 49
    assert columns[-1] == "chosen_name" and "idx_packs_chosen_name" in indexes


# --- a rename no switch made ---


def test_a_name_windows_cannot_open_is_renamed_and_the_list_says_why(client):
    """A folder whose name ends in a dot is one Windows cannot open over
    the share. The chain takes the dot off whatever is switched on, so
    the list offers the rename with no switch to name, and says why."""
    from tests.unit.test_import_review import _packs

    _packs(_models_root(client.config), {"Fantasy": ["Ankh."]})
    _to_names(client)

    listing = _flat(client.get(LIST).text)

    pack_id = _pack(client.config, "Ankh.")["id"]
    assert 'value="Ankh"' in _box(listing, pack_id)
    why = listing[listing.index(f'<div id="names-why-{pack_id}">') :]
    assert why[: why.index("</div>")].endswith(
        "Windows cannot open a folder whose name ends in a space or a dot."
    )
