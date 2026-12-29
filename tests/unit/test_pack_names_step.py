"""The wizard's Pack names step.

Between a library's index and its thumbnails, the rules that name a
download are offered for its packs. Each rule a switch that saves itself,
how many packs it renames there and a few of them, what the switched-on
rules come to with the whole list to download, and Skip. Nothing is
renamed yet.
"""

from __future__ import annotations


import pytest
from fastapi.testclient import TestClient
from markupsafe import escape

from tests.unit.test_import_review import _import, _latest, _login, _packs
from tests.unit.test_import_wizard import _index, _post, _read, _skip_names, _states, _step
from tests.unit.test_library_walks import _config
from tests.unit.test_library_writers import _conn, _read_only
from tests.unit.test_webui_import import _csrf
from omnichest3d import library_db, library_folders
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.naming.sanitize import NameRule
from omnichest3d.planning import pack_renames
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password

STL_LIB, MODELS = 1, 2


@pytest.fixture
def config(tmp_path):
    return _names_config(tmp_path)


def _names_config(tmp_path):
    """stl_lib holds Cat/Elf, imported long ago. Models holds one library's
    kind of names, on disk only: one with underscores, one shouted, one copy
    of another, and one with the ` - ` its owner typed."""
    config = _config(tmp_path)
    _packs(tmp_path / "stl_lib", {"Cat": ["Elf"]})
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    _packs(
        tmp_path / "Models",
        {
            "Gambrel": ["Isaac_Curtis", "Hollow Kettle", "Hollow Kettle (2)"],
            "Fantasy": ["Botanicum Miniatures - Agony and Temptation", "CHRISTMAS SNOWBALLS"],
        },
    )
    return config


@pytest.fixture
def client(config):
    yield from _names_client(config)


def _names_client(config):
    """An app over `config`, logged in as the admin "owner"; "guest" is a
    viewer."""
    conn = _conn(config)
    try:
        admin = library_db.add_user(conn, "owner", "admin")
        library_db.set_user_password_hash(conn, admin, hash_password("testpass123"))
        viewer = library_db.add_user(conn, "guest", "viewer")
        library_db.set_user_password_hash(conn, viewer, hash_password("testpass123"))
    finally:
        conn.close()
    with TestClient(create_app(config)) as c:
        c.config = config
        _login(c, "owner")
        yield c


def _to_names(client) -> str:
    """Models read and indexed through its wizard: at its pack names."""
    _read(client, MODELS)
    _index(client, MODELS)
    return client.get(f"/admin/libraries/add/{MODELS}").text


def _switch(client, rule: str, on: bool, back: str = f"/admin/libraries/add/{MODELS}", **headers):
    data = {"csrf_token": _csrf(client.get("/admin/libraries").text), "rule": rule, "back": back}
    # The hidden "off", then the box's "on" when it is ticked.
    data["value"] = ["off", "on"] if on else ["off"]
    return client.post(f"/admin/libraries/{MODELS}/names/rule", data=data, headers=headers, follow_redirects=False)


def _flat(text: str) -> str:
    return " ".join(text.split())


# --- where the step stands ---


def test_the_step_opens_after_the_index_and_before_the_thumbnails(client):
    _read(client, MODELS)
    assert _states(client.get(f"/admin/libraries/add/{MODELS}").text)[4] == "closed"

    page = _to_names(client)
    step = _step(page, 4)

    assert _states(page) == {1: "done", 2: "done", 3: "done", 4: "open", 5: "closed"}
    # What the step does, and what its list is for, in the (i) after its
    # title, not in the card.
    about = " ".join(step.split("</h3>")[0].split())
    assert "Its pack folders can be renamed by the rules that name new downloads" in about
    assert "or the step skipped" in about
    assert "any new name can be typed over by hand" in about
    assert "saved as soon as you leave its box, so the tab can be closed at any time" in about
    assert "Pack folders can be renamed" not in step.split("</h3>")[1]
    assert "Turn underscores and plus signs into spaces" in step
    assert "Write all-capitals names in ordinary capitals" in step
    assert ">Skip</button>" in step
    assert ">Rename 2 packs</button>" in step
    section = _flat(client.get(f"/admin/libraries?library={MODELS}").text)
    assert "step 4 of 5, pack names." in section
    assert "Waits for your answer" in section


def test_what_the_defaults_come_to_with_each_rules_own_count(client):
    step = _step(_to_names(client), 4)

    # Every rule (the hyphens too): the shouted name and the underscored
    # one renamed; the copy kept, its name taken; the ` - ` its owner
    # typed left as it is.
    assert '<a href="/admin/libraries/2/names/list" target="_blank" rel="noopener"' in step
    assert (
        "<strong>2 packs will be renamed.</strong></a> 1 keeps its name: another pack in its category has the new name."
    ) in step
    assert 'id="name-rule-underscores" name="value" value="on" checked' in step
    assert 'id="name-rule-hyphens" name="value" value="on" checked' in step
    assert "Botanicum Miniatures Agony and Temptation" not in step
    assert '<td><a href="/packs/' in step and ">Hollow Kettle (2)</a></td> <td>Hollow Kettle</td>" in step

    # A switch off still says what it would do.
    _switch(client, "shouted", False)
    step = _step(client.get(f"/admin/libraries/add/{MODELS}").text, 4)
    assert (
        '<span class="pack-names-old">CHRISTMAS SNOWBALLS</span> → '
        '<span class="pack-names-new">Christmas Snowballs</span>'
    ) in step


def test_each_rule_says_on_its_row_what_it_does(client):
    """`bundle-...-1qvlde.zip` → `bundle-...-1qvlde` did not say whether
    a ZIP file was renamed or a folder. Each row's tooltip is the help
    Settings and the wizard show for the rule, with no name of a real
    pack in it."""
    step = _step(_to_names(client), 4)

    for rule, shown in pack_renames.RULES_SHOWN.items():
        assert f'title="{escape(shown.help)}">' in step, rule
        assert f'class="pack-names-help">{escape(pack_renames.RULE_LABELS[rule])}</label>' in step
    assert "Only the name of the folder changes." in pack_renames.RULES_SHOWN[NameRule.ARCHIVE_WORDS].help


def test_a_switch_saves_itself_recounts_and_survives_a_reload(client, config):
    _packs(config.other_library_paths[0], {"Fantasy": ["Sea-grub-destroyer"]})
    _to_names(client)
    assert "<strong>3 packs will be renamed.</strong>" in _step(client.get(f"/admin/libraries/add/{MODELS}").text, 4)

    redrawn = _switch(client, "hyphens", False, **{"HX-Request": "true"})

    assert redrawn.status_code == 200
    assert 'id="pack-names"' in redrawn.text and "<html" not in redrawn.text
    assert "<strong>2 packs will be renamed.</strong>" in _flat(redrawn.text)
    reloaded = _step(client.get(f"/admin/libraries/add/{MODELS}").text, 4)
    assert 'id="name-rule-hyphens" name="value" value="on">' in reloaded
    assert "<strong>2 packs will be renamed.</strong>" in reloaded

    plain = _switch(client, "underscores", False)

    assert plain.status_code == 303 and plain.headers["location"] == f"/admin/libraries/add/{MODELS}"
    reloaded = _step(client.get(f"/admin/libraries/add/{MODELS}").text, 4)
    assert 'id="name-rule-underscores" name="value" value="on">' in reloaded
    assert "<strong>1 pack will be renamed.</strong>" in reloaded


def test_a_switch_touches_only_its_own_rule(client):
    """Read and written in one statement, from what is stored rather than
    from the page the admin pressed it on: two switches pressed on two
    pages drawn before either, both stand (an edit touches only its own
    field)."""
    _to_names(client)
    conn = _conn(client.config)
    try:
        drawn = library_folders.folder(conn, MODELS)
        pack_renames.switch_rule(conn, drawn, NameRule.HYPHENS, False)
        pack_renames.switch_rule(conn, drawn, NameRule.SHOUTED, False)
        stored = pack_renames.rules_of(library_folders.folder(conn, MODELS))
    finally:
        conn.close()

    assert stored == pack_renames.DEFAULT_RULES - {NameRule.HYPHENS, NameRule.SHOUTED}


def test_a_rule_that_is_no_switch_is_refused(client):
    _to_names(client)

    assert _switch(client, "hyphen", True).status_code == 400


def test_a_return_address_is_the_wizard_or_the_names_page_only(client):
    _to_names(client)

    for forged in ("/packs", "//evil.example/admin/libraries/add/2", "/admin/libraries/add/1"):
        r = _switch(client, "emoji", True, back=forged)
        assert r.headers["location"] == f"/admin/libraries/{MODELS}/names", forged


# --- the whole list ---


def test_the_whole_list_is_a_page_by_category_that_follows_the_switches(client, config):
    """The text file as "a human-readable html file which opens in a new
    tab"."""
    _packs(config.other_library_paths[0], {"Fantasy": ["Sea-grub-destroyer"]})
    _to_names(client)

    r = client.get(f"/admin/libraries/{MODELS}/names/list")
    page = _flat(r.text)

    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert "<h2>Pack names in “Models”</h2>" in page
    assert "Rules switched on: Remove creator tags; " in page and "Smart hyphen adjustment" in page
    assert "<strong>3 packs will be renamed.</strong> 1 keeps its name: another pack has the new name." in page
    # By category, what a rename takes out marked, the new name in a box, and why.
    assert page.index(">Fantasy <span") < page.index(">Gambrel <span")
    assert ">Isaac<del>_</del>Curtis</a>" in page and 'name="new_name" value="Isaac Curtis"' in page
    assert "Turn underscores and plus signs into spaces" in page
    assert ">C<del>HRISTMAS</del> S<del>NOWBALLS</del></a>" in page
    assert "Keeps its name: another pack has it," in page and ">Hollow Kettle</a>." in page

    assert ">Sea<del>-</del>grub<del>-</del>destroyer</a>" in page and 'value="Sea grub destroyer"' in page
    assert ">Botanicum Miniatures - Agony and Temptation</a>" not in page

    _switch(client, "hyphens", False)

    page = _flat(client.get(f"/admin/libraries/{MODELS}/names/list").text)
    assert "<strong>2 packs will be renamed.</strong>" in page
    assert "Sea<del>-</del>grub" not in page and "Smart hyphen adjustment" not in page


def test_a_name_keeps_its_doubled_space_on_the_list(client, config):
    """The page would fold `Ada  wong` into one space; a removed doubled
    space would then be a mark around nothing."""
    _packs(config.other_library_paths[0], {"Fantasy": ["Ada  wong"]})
    _to_names(client)

    page = client.get(f"/admin/libraries/{MODELS}/names/list").text

    assert ">Ada<del> </del> wong</a>" in page


# --- Skip ---


def test_skip_answers_the_step_and_opens_the_thumbnails(client):
    _to_names(client)

    r = _skip_names(client, MODELS)
    page = client.get(f"/admin/libraries/add/{MODELS}").text
    answered = _latest(client.config, MODELS)

    assert r.headers["location"] == f"/admin/libraries/add/{MODELS}"
    assert _states(page)[4] == "done" and _states(page)[5] == "open"
    assert "wizard-step-word" not in _step(page, 4) and "every pack kept its name" in _step(page, 4)
    assert "every pack kept its name" in _step(page, 4)
    assert answered["names_answered_at"] is not None and answered["names_answered_by"] is not None

    # Pressed again, the first answer stands.
    _skip_names(client, MODELS)
    assert _latest(client.config, MODELS)["names_answered_at"] == answered["names_answered_at"]


def test_skip_answers_nothing_for_a_library_not_at_the_step(client):
    _read(client, MODELS)

    _skip_names(client, MODELS)
    _post(client, f"/admin/libraries/{STL_LIB}/names/skip")

    assert _latest(client.config, MODELS)["names_answered_at"] is None
    assert _latest(client.config, STL_LIB)["names_answered_at"] is None


def test_a_library_that_cannot_be_written_offers_only_skip(client, monkeypatch):
    _to_names(client)
    _read_only(monkeypatch, client.config.stl_out_path.parent / "Models")

    step = _step(client.get(f"/admin/libraries/add/{MODELS}").text, 4)

    assert "“Models” is read-only (the share is mounted read-only), so nothing in it can be renamed." in step
    assert 'name="rule"' not in step and "will be renamed" not in step
    assert ">Skip</button>" in step


# --- outside the wizard ---


def test_an_imported_library_has_its_own_page_without_skip(client):
    section = _flat(client.get(f"/admin/libraries?library={STL_LIB}").text)
    assert f'<a class="button secondary" href="/admin/libraries/{STL_LIB}/names">Rename packs…</a>' in section

    page = _flat(client.get(f"/admin/libraries/{STL_LIB}/names").text)

    head = page.split("<h2>")[1].split("</h2>")[0]
    assert head.startswith('Pack names: stl_lib <span class="help">')
    assert "any new name can be typed over by hand" in head
    assert "or the step skipped" not in head and ">Skip</button>" not in page
    assert "<strong>No pack will be renamed.</strong>" in page


def test_a_switch_on_the_own_page_comes_back_to_it(client):
    page = f"/admin/libraries/{MODELS}/names"
    _to_names(client)

    r = _switch(client, "emoji", False, back=page)

    assert r.headers["location"] == page


def test_a_library_in_its_wizard_is_led_there_not_to_the_own_page(client):
    _to_names(client)
    section = _flat(client.get(f"/admin/libraries?library={MODELS}").text)

    assert "Continue on its page" in section and f"/admin/libraries/{MODELS}/names" not in section

    _skip_names(client, MODELS)
    _post(client, f"/admin/libraries/{MODELS}/thumbnails/hold", back=f"/admin/libraries/add/{MODELS}")
    section = _flat(client.get(f"/admin/libraries?library={MODELS}").text)

    assert f'<a class="button secondary" href="/admin/libraries/{MODELS}/names">Rename packs…</a>' in section


def test_viewers_never_see_the_page_or_the_list(client):
    _to_names(client)
    client.post("/logout", data={"csrf_token": _csrf(client.get("/packs").text)})
    _login(client, "guest")

    for url in (f"/admin/libraries/{MODELS}/names", f"/admin/libraries/{MODELS}/names/list"):
        r = client.get(url, follow_redirects=False)
        assert r.status_code != 200 and "Isaac" not in r.text, url
    token = _csrf(client.get("/packs").text)
    r = client.post(
        f"/admin/libraries/{MODELS}/names/rule",
        data={"csrf_token": token, "rule": "hyphens", "value": "on"},
        follow_redirects=False,
    )
    assert r.status_code != 200 and r.status_code != 303


# --- the schema ---


def test_a_database_at_schema_46_gains_the_step_answered_where_it_is_past(tmp_path):
    """The step comes before the thumbnails, so an import whose wizard was
    past them is past it too - its thumbnails answered, or released with
    nothing left to ask - and one still at the thumbnails is asked."""
    config = _config(tmp_path)
    conn = _conn(config)
    try:
        library_folders.sync(conn, config)
        conn.execute("UPDATE library_folders SET thumbnails_held_at = 'held' WHERE id = 1")
        conn.execute("DROP INDEX IF EXISTS idx_library_imports_names_answered_by")
        conn.execute("ALTER TABLE library_imports DROP COLUMN names_answered_by")
        conn.execute("ALTER TABLE library_imports DROP COLUMN names_answered_at")
        conn.execute("ALTER TABLE library_folders DROP COLUMN name_rules")
        for row in (
            (7, 1, 1, "finished", "F7", None),  # held, unanswered: asked
            (8, 2, 1, "finished", "F8", "T8"),  # thumbnails answered: past it
            (9, 2, 1, "finished", "F9", None),  # released, nothing asked: past it
            (10, 2, 0, "finished", "F10", None),  # not a first reading
            (11, 1, 1, "running", None, None),  # still indexing
        ):
            conn.execute(
                "INSERT INTO library_imports (id, folder_id, review_wanted, status, finished_at, "
                "thumbnails_answered_at, started_at, stages) VALUES (?, ?, ?, ?, ?, ?, 'x', '[]')",
                row,
            )
        conn.execute("PRAGMA user_version = 46")
        conn.commit()
        library_db.initialize_schema(conn)
        answered = dict(conn.execute("SELECT id, names_answered_at FROM library_imports").fetchall())
        rules = conn.execute("SELECT name_rules FROM library_folders").fetchall()
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        indexes = {r[1] for r in conn.execute("PRAGMA index_list(library_imports)")}
    finally:
        conn.close()

    assert version == library_db._SCHEMA_VERSION >= 47
    assert answered == {7: None, 8: "T8", 9: "F9", 10: None, 11: None}
    assert {row[0] for row in rules} == {None}
    assert "idx_library_imports_names_answered_by" in indexes
