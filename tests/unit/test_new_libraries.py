# ruff: noqa: F811 - the fixtures of test_import_wizard.py are named again as arguments
"""What adding a library does by itself: the choices under *New libraries*
in Settings, the packs renamed before the covers, and the list of what was
changed."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from tests.unit.folding import sections
from tests.unit.test_add_library import _add_all, _one_press, _page, _seen_by_viewers, _text
from tests.unit.test_import_review import _import, _latest, _packs
from tests.unit.test_import_wizard import MODELS, _post
from tests.unit.test_import_wizard import client, config  # noqa: F401 - fixtures
from tests.unit.test_library_walks import _config
from tests.unit.test_library_writers import _conn
from tests.unit.test_webui_import import _csrf
from omnichest3d import library_db, library_folders, new_libraries, settings, share_address
from omnichest3d.execution import library_import as import_mod
from omnichest3d.execution import rename_packs as rename_mod
from omnichest3d.naming.marketing_strings import load_with_override
from omnichest3d.naming.sanitize import NameRule, pack_key
from omnichest3d.planning import pack_renames
from omnichest3d.webui import library_looks


@pytest.fixture
def untidy(tmp_path):
    """A library to add whose packs' names the rules would tidy: three
    renamed, two that would take one name, and one tidy already."""
    root = tmp_path / "Untidy"
    _packs(root, {"Vases": ["Dragon_Vase", "TUG BOAT", "Moon Vase"], "Toys": ["Desk-gears (1)", "Cube", "Cube (1)"]})
    return root


def _choose(client, slug: str, *values: str):
    r = client.post(
        f"/admin/settings/{slug}",
        data={"csrf_token": _csrf(client.get("/admin/libraries").text), "value": list(values)},
        headers={"hx-request": "true"},
    )
    assert r.status_code == 200
    return r.text


def _library(config, path: Path):
    conn = _conn(config)
    try:
        return library_folders.folder_at(conn, str(path))
    finally:
        conn.close()


def _listed(config, folder_id: int) -> dict[str, tuple[str, str]]:
    conn = _conn(config)
    try:
        return {row["path"]: (row["became"], row["reason"]) for row in library_db.library_changes(conn, folder_id)}
    finally:
        conn.close()


def _folders(root: Path) -> set[str]:
    return {pack.relative_to(root).as_posix() for pack in root.glob("*/*")}


def _files(root: Path) -> list[tuple[str, bytes]]:
    return sorted((path.name, path.read_bytes()) for path in root.rglob("*.stl"))


TIDY = {"Vases/Dragon Vase", "Vases/Tug Boat", "Vases/Moon Vase", "Toys/Desk gears", "Toys/Cube", "Toys/Cube (1)"}


# --- Settings ---


def test_the_choices_start_as_the_setup_wizard_has_them(config):
    conn = _conn(config)
    try:
        assert new_libraries.choices(conn) == new_libraries.Choices(
            draw_thumbnails=True, rename_packs=False, rules=frozenset(NameRule), monitored=True
        )
    finally:
        conn.close()


@pytest.mark.parametrize("rule", list(NameRule))
def test_each_example_is_what_its_rule_does(rule, tmp_path):
    shown = pack_renames.RULES_SHOWN[rule]
    marketing = load_with_override(tmp_path)

    for rules in ({rule}, set(NameRule)):
        assert pack_key(shown.before, marketing, rules=rules, keep_leading_underscore=True).name == shown.after


def test_the_rules_are_folded_while_packs_are_not_renamed(client):
    """A long list of gray rows to scroll by at every visit."""
    fold = "setting-new-library-rules"
    assert sections(client.get("/admin/settings").text)[fold] is False

    assert sections(_choose(client, "new-library-rename", "off", "on"))[fold] is True
    assert sections(_choose(client, "new-library-rules", "emoji"))[fold] is True  # a rule changed leaves it open
    assert sections(client.get("/admin/settings").text)[fold] is True
    assert sections(_choose(client, "new-library-rename", "off"))[fold] is False


def test_the_rules_can_be_changed_only_while_packs_are_renamed(client):
    page = client.get("/admin/settings").text
    section = page[page.index("New libraries") :]
    assert section.count('id="naming-rule-') == 2 * len(NameRule)  # the box and its (i)
    assert 'class="naming-rules is-off"' in section and page.count("disabled>") >= len(NameRule)

    row = _choose(client, "new-library-rename", "off", "on")
    assert 'class="naming-rules"' in row and "disabled" not in row

    table = _choose(client, "new-library-rules", "emoji", "hyphens")
    assert table.count(" checked") == 2 and 'id="setting-new-library-rules"' in table
    assert _choose(client, "new-library-rules").count(" checked") == 0
    assert _choose(client, "new-library-rules", "nonsense").count(" checked") == 0
    conn = _conn(client.config)
    try:
        assert new_libraries.choices(conn).rules == frozenset()
    finally:
        conn.close()


def test_monitoring_is_offered_only_where_the_tool_monitors(client, tmp_path, monkeypatch):
    monkeypatch.setattr(library_looks, "looks_here", lambda: False)
    assert "Monitor new libraries" not in client.get("/admin/settings").text
    assert "Monitoring:" not in _text(_page(client, tmp_path / "Other"))

    monkeypatch.setattr(library_looks, "looks_here", lambda: True)
    assert "Monitor new libraries" in client.get("/admin/settings").text
    assert "Monitoring: on." in _text(_page(client, tmp_path / "Other"))
    _choose(client, "new-library-monitored", "off")
    assert "Monitoring: off." in _text(_page(client, tmp_path / "Other"))
    monkeypatch.setattr(share_address, "on_another_computer", lambda path: True)
    assert "Monitoring: not possible, because this folder is on another machine." in _text(
        _page(client, tmp_path / "Other")
    )


# --- one press, as chosen ---


def test_nothing_is_renamed_until_it_is_asked_for(client, untidy):
    before = _folders(untidy)
    assert "Naming rules: no pack is renamed." in _text(_page(client, untidy))
    _add_all(client, untidy)

    library = _library(client.config, untidy)
    assert _folders(untidy) == before and _listed(client.config, library.id) == {}
    tab = _text(client.get(f"/admin/libraries?library={library.id}").text)
    assert "“Untidy” is ready" in tab and "Changed while" not in tab and "Pack names" not in tab


def test_the_packs_are_renamed_before_the_library_is_ready(client, untidy):
    _choose(client, "new-library-rename", "off", "on")
    files = _files(untidy)
    assert "packs are renamed by 12 of the 12 rules" in _text(_page(client, untidy))
    _add_all(client, untidy)

    library = _library(client.config, untidy)
    assert _folders(untidy) == TIDY and _files(untidy) == files
    assert _listed(client.config, library.id) == {
        "Vases/Dragon_Vase": ("Vases/Dragon Vase", "Turn underscores and plus signs into spaces"),
        "Vases/TUG BOAT": ("Vases/Tug Boat", "Write all-capitals names in ordinary capitals"),
        "Toys/Desk-gears (1)": ("Toys/Desk gears", "Smart hyphen adjustment; Remove a trailing (1), (2)…"),
    }
    assert {"Dragon Vase", "Tug Boat", "Desk gears", "Cube (1)"} <= _seen_by_viewers(client.config)
    stages = {stage["key"]: stage for stage in json.loads(_latest(client.config, library.id)["stages"])}
    assert stages["names"]["lines"] == [
        "3 packs renamed.",
        "1 pack kept the old name, because the new name is taken or cannot be used.",
    ]
    assert stages["names"]["finished_at"] <= stages["covers"]["started_at"]
    # Each can be put back from its page.
    conn = _conn(client.config)
    try:
        assert library_db.renamed_pack_count(conn, library.id) == 3
    finally:
        conn.close()


def test_the_list_of_changes_is_on_the_tab_and_downloads(client, untidy, monkeypatch):
    _choose(client, "new-library-rename", "off", "on")
    _add_all(client, untidy)
    library = _library(client.config, untidy)

    tab = client.get(f"/admin/libraries?library={library.id}").text
    assert "What was changed Naming rules 3 packs renamed Show every change" in _text(tab)
    assert f"/admin/libraries/{library.id}/changes.txt" in tab
    page = client.get(f"/admin/libraries/{library.id}/changes").text
    assert "Vases/Dragon_Vase" in page and ">Vases/Dragon Vase</a>" in page
    text = client.get(f"/admin/libraries/{library.id}/changes.txt")
    rows = [line.split("\t") for line in text.text.splitlines()[1:]]
    assert len(rows) == 3 and all(len(row) == 8 for row in rows)
    assert rows[0][1:7] == ["Naming rules", "renamed", "pack", "", "Toys/Desk-gears (1)", "Toys/Desk gears"]
    assert 'filename="changes-in-Untidy.txt"' in text.headers["content-disposition"]

    from omnichest3d.webui import routes_admin_libraries

    monkeypatch.setattr(routes_admin_libraries, "CHANGES_SHOWN", 2)
    second = _text(client.get(f"/admin/libraries/{library.id}/changes?page=2").text)
    assert "3 to 3 of 3" in second and "Tug Boat" in second and "Desk gears" not in second

    # A refresh renames nothing, and keeps the list.
    (untidy / "Vases" / "Late_Vase").mkdir()
    (untidy / "Vases" / "Late_Vase" / "a.stl").write_bytes((untidy / "Toys" / "Cube" / "cube0.stl").read_bytes())
    _import(client.config, library.id)
    assert "Vases/Late_Vase" in _folders(untidy) and len(_listed(client.config, library.id)) == 3


def test_a_library_with_nothing_changed_says_so(client):
    assert "changed nothing on the share" in client.get(f"/admin/libraries/{MODELS}/changes").text


def test_only_the_checked_rules_rename(client, untidy):
    _choose(client, "new-library-rename", "off", "on")
    _choose(client, "new-library-rules", NameRule.UNDERSCORES.value)
    assert "packs are renamed by 1 of the 12 rules" in _text(_page(client, untidy))
    _add_all(client, untidy)

    library = _library(client.config, untidy)
    assert set(_listed(client.config, library.id)) == {"Vases/Dragon_Vase"}
    # Its own rules start the same, on its Pack names page.
    assert pack_renames.rules_of(library) == {NameRule.UNDERSCORES}


def test_a_read_only_share_is_passed_over(client, untidy, monkeypatch):
    _choose(client, "new-library-rename", "off", "on")
    before = _folders(untidy)
    real = library_folders.is_read_only
    monkeypatch.setattr(library_folders, "is_read_only", lambda path: str(path) == str(untidy) or real(path))
    assert "Naming rules: skipped, because this share is read-only." in _text(_page(client, untidy))
    _add_all(client, untidy)

    library = _library(client.config, untidy)
    assert library.read_only and _folders(untidy) == before
    latest = _latest(client.config, library.id)
    assert latest["status"] == "finished" and "the share is read-only" in latest["stages"]


def test_thumbnails_not_wanted_wait_to_be_started(client, untidy):
    _choose(client, "new-library-thumbnails", "off")
    assert "Thumbnails: not drawn until you start the thumbnails" in _text(_page(client, untidy))
    _add_all(client, untidy)

    library = _library(client.config, untidy)
    assert library.thumbnails_held_at is not None and _latest(client.config, library.id)["status"] == "finished"
    assert "Thumbnails are paused for this library" in _text(
        client.get(f"/admin/libraries?library={library.id}").text
    )


def test_step_by_step_starts_with_the_same_rules_and_renames_nothing(client, untidy):
    _choose(client, "new-library-rename", "off", "on")
    _choose(client, "new-library-rules", NameRule.EMOJI.value)
    _choose(client, "new-library-monitored", "off")
    before = _folders(untidy)
    _post(client, "/admin/libraries/add", path=str(untidy))
    library = _library(client.config, untidy)
    _import(client.config, library.id)

    conn = _conn(client.config)
    try:
        watched = library_db.library_schedule(conn, library.id).watched
    finally:
        conn.close()
    assert _latest(client.config, library.id)["status"] == "review" and _folders(untidy) == before
    assert pack_renames.rules_of(library) == {NameRule.EMOJI} and watched is False


# --- stopped, and gone on with ---


def _stop_after_one_rename(monkeypatch):
    """The adding's renaming, cut off by a restart after its first pack."""
    cancel = threading.Event()
    real = rename_mod.renaming.apply_rename

    def one(*args, **kwargs):
        real(*args, **kwargs)
        cancel.set()

    monkeypatch.setattr(rename_mod.renaming, "apply_rename", one)
    return cancel


def test_a_restart_goes_on_renaming_whatever_settings_say_by_then(config, untidy, monkeypatch):
    conn = _conn(config)
    try:
        library_folders.sync(conn, config)
        library = library_folders.add(conn, config, str(untidy), user_id=None)
        with monkeypatch.context() as patched:
            _one_press(config, library.id, renames=True, cancel=_stop_after_one_rename(patched))
        assert _latest(config, library.id)["status"] == "running" and len(_listed(config, library.id)) == 1
        settings.save(conn, settings.NEW_LIBRARY_RENAME, "off", user_id=None)
        # The startup's resume says nothing of how it was begun.
        _import(config, library.id)
    finally:
        conn.close()

    latest = _latest(config, library.id)
    assert latest["status"] == "finished" and latest["ready_at"] and _folders(untidy) == TIDY
    assert len(_listed(config, library.id)) == 3 and "3 packs renamed." in latest["stages"]


def test_a_pack_that_cannot_be_renamed_is_said_and_the_rest_go_on(config, untidy, monkeypatch):
    real = rename_mod.renaming.library_moves.move

    def refuses(source, destination, *args):
        if source.name == "TUG BOAT":
            raise PermissionError(13, "Permission denied")
        return real(source, destination, *args)

    monkeypatch.setattr(rename_mod.renaming.library_moves, "move", refuses)
    conn = _conn(config)
    try:
        library_folders.sync(conn, config)
        library = library_folders.add(conn, config, str(untidy), user_id=None)
    finally:
        conn.close()
    result = _one_press(config, library.id, renames=True)

    # The task list says that something was left, and the log why.
    assert result.splitlines()[1:3] == [
        "Changed: Naming rules (2 packs renamed).",
        "1 item could not be read or changed. The log says why.",
    ]
    latest = _latest(config, library.id)
    assert latest["status"] == "finished" and (untidy / "Vases" / "TUG BOAT").is_dir()
    assert "“TUG BOAT” could not be renamed" in json.loads(latest["stages"])[3]["lines"][2]
    assert len(_listed(config, library.id)) == 2


def test_the_checks_find_what_the_walk_saw_under_the_old_name(config, untidy):
    """The Clean-up checks use what the first walk saw, by folder."""
    conn = _conn(config)
    try:
        library_folders.sync(conn, config)
        library = library_folders.add(conn, config, str(untidy), user_id=None)
    finally:
        conn.close()
    seen: list[set[str]] = []
    _one_press(
        config, library.id, renames=True,
        checks=[import_mod.CleanupCheck("Checking", lambda cancel, walked: seen.append(set(walked.packs)) or [])],
    )

    assert seen == [{str(untidy / pack) for pack in TIDY}]


# --- the rows ---


def test_the_list_goes_with_a_forgotten_library(client, untidy):
    _choose(client, "new-library-rename", "off", "on")
    _add_all(client, untidy)
    library = _library(client.config, untidy)
    conn = _conn(client.config)
    try:
        library_db.mark_library_folder_forgotten(conn, library.id, None)
        assert conn.execute("SELECT COUNT(*) FROM import_changes").fetchone()[0] == 0
    finally:
        conn.close()


def test_a_database_at_schema_96_gains_the_column_and_the_table(tmp_path):
    config = _config(tmp_path)
    conn = _conn(config)
    try:
        conn.execute("DROP TABLE import_changes")
        conn.execute("ALTER TABLE library_imports DROP COLUMN rename_packs")
        library_folders.sync(conn, config)
        conn.execute(
            "INSERT INTO library_imports (started_at, status, stages, folder_id, unattended) "
            "VALUES ('x', 'paused', '[]', 1, 1)"
        )
        conn.execute("PRAGMA user_version = 96")
        conn.commit()
        library_db.initialize_schema(conn)
        assert conn.execute("SELECT rename_packs FROM library_imports").fetchone()[0] == 0
        assert library_db.library_changes(conn, 1) == []
    finally:
        conn.close()
