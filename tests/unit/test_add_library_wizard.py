# ruff: noqa: F811 - the fixtures of test_import_wizard.py are named again as arguments
"""*With the wizard…*: the choices of *New libraries* gone through for one
library before it is added. What is changed there counts for that library
only."""

from __future__ import annotations

import html
import re
import threading
from urllib.parse import parse_qsl, urlencode, urlsplit

import pytest

from tests.unit.test_add_library import _files, _page, _text
from tests.unit.test_import_review import _latest, _packs
from tests.unit.test_import_wizard import OTHER, _post
from tests.unit.test_import_wizard import client, config  # noqa: F401 - fixtures
from tests.unit.test_library_writers import _conn
from tests.unit.test_new_libraries import _choose, _folders, _library, _listed
from tests.unit.test_webui_import import _wait
from omnichest3d import library_db, library_folders, new_libraries, share_address
from omnichest3d.naming.sanitize import NameRule
from omnichest3d.planning import pack_renames
from omnichest3d.webui import library_looks, new_library_pages
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.job_payloads import ForLibrary

WIZARD = new_library_pages.WIZARD
#: Every choice away from what Settings starts with.
OTHERWISE = new_libraries.Choices(
    draw_thumbnails=False,
    rename_packs=True,
    rules=frozenset({NameRule.UNDERSCORES}),
    monitored=False,
    cleanup=("junk", "windows_names"),
    modelless="delete",
)


@pytest.fixture
def untidy(tmp_path):
    root = tmp_path / "Untidy"
    _packs(root, {"Vases": ["Dragon_Vase", "TUG BOAT"], "Toys": ["Cube"]})
    # Large enough that the junk is no quarter of the library.
    (root / "Toys" / "Cube" / "large.stl").write_bytes(b"solid large" + b" " * 4096)
    (root / "Toys" / "Cube" / "Thumbs.db").write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(60))
    return root


def _step(client, path, step: str = "covers", chosen: dict | None = None):
    return client.get(f"{WIZARD}?{urlencode({'path': str(path), 'step': step, **(chosen or {})})}")


def _fields(page: str, form: str) -> list[tuple[str, str]]:
    """What the browser would send of `form`, by its opening tag: hidden
    fields, checked boxes and the selected options, in order."""
    inside = page[page.index(form) :]
    inside = inside[: inside.index("</form>")]
    sent = []
    for tag in re.findall(r"<input[^>]*>|<select[^>]*>|<option[^>]*>", inside):
        name = re.search(r' name="([^"]*)"', tag)
        value = html.unescape((re.search(r' value="([^"]*)"', tag) or ["", ""])[1])
        if tag.startswith("<select"):
            select = name[1]
        elif tag.startswith("<option"):
            if " selected" in tag:
                sent.append((select, value))
        elif name and ("checkbox" not in tag or " checked" in tag) and " disabled" not in tag:
            sent.append((name[1], value))
    return sent


def _saved(config) -> dict:
    conn = _conn(config)
    try:
        return {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM settings")}
    finally:
        conn.close()


# --- the choices and the address ---


def test_the_address_carries_every_choice_there_and_back():
    carried = new_library_pages.carried(OTHERWISE)
    assert new_library_pages.chosen_in(carried.items(), new_libraries.Choices()) == OTHERWISE
    none = new_libraries.Choices(rules=frozenset(), cleanup=())
    assert new_library_pages.chosen_in(new_library_pages.carried(none).items(), OTHERWISE) == none
    # Every choice there is, so one added later cannot be left out.
    assert len(carried) == len(new_libraries.Choices.__dataclass_fields__)


def test_a_choice_not_named_starts_as_in_settings():
    assert new_library_pages.chosen_in([("path", "/x"), ("thumbnails", "off"), ("thumbnails", "on")], OTHERWISE) == (
        new_libraries.Choices(**{**OTHERWISE.__dict__, "draw_thumbnails": True})
    )


@pytest.mark.parametrize("field", ["thumbnails", "rename", "rules", "cleanup", "modelless", "monitored"])
def test_a_value_no_page_offers_is_refused(client, untidy, field):
    assert _step(client, untidy, chosen={field: "nonsense"}).status_code == 400
    assert _post(client, "/admin/libraries/add/all", path=str(untidy), **{field: "nonsense"}).status_code == 400
    assert _library(client.config, untidy) is None


# --- its pages ---


def test_the_add_page_leads_to_the_wizard_with_what_settings_has(client, untidy):
    _choose(client, "new-library-rename", "off", "on")
    page = _page(client, untidy)
    address = html.unescape(re.search(r'href="([^"]+)">With the wizard…</a>', page)[1])
    sent = dict(parse_qsl(urlsplit(address).query, keep_blank_values=True))
    assert sent["path"] == str(untidy) and sent["step"] == "covers" and sent["rename"] == "on"
    first = client.get(address).text
    assert "The choices start as set in Settings." in first and "Draw thumbnails when a library is added" in first
    assert ">Cancel</a>" in first and ">Back</button>" not in first


def test_the_wizard_is_not_offered_where_nothing_can_be_chosen(client, tmp_path):
    unsorted = _files(tmp_path / "Unsorted", "Dragon/vase.stl")
    assert re.search(r"disabled>With the wizard…</button>", _page(client, unsorted))
    (tmp_path / "Empty").mkdir()
    assert "With the wizard…" not in _page(client, tmp_path / "Empty")


@pytest.mark.parametrize("monitors", [True, False])
def test_each_step_sends_every_choice_as_it_shows_it(client, untidy, monkeypatch, monitors):
    """Next, pressed on each step with nothing touched, changes nothing."""
    monkeypatch.setattr(library_looks, "looks_here", lambda: monitors)
    steps = [step.key for step in new_library_pages.steps(monitors=monitors)]
    assert ("monitoring" in steps) is monitors
    chosen = new_library_pages.carried(OTHERWISE)
    for step in steps[:-1]:
        page = _step(client, untidy, step, chosen).text
        sent = _fields(page, 'id="library-wizard"')
        assert new_library_pages.chosen_in(sent, new_libraries.Choices()) == OTHERWISE, step
        assert ("path", str(untidy)) in sent
    assert ("monitoring" in steps) or _step(client, untidy, "monitoring").status_code == 404
    last = _step(client, untidy, "library", chosen).text
    for form in ('id="library-check"', 'action="/admin/libraries/add/all"', 'id="library-wizard"'):
        assert new_library_pages.chosen_in(_fields(last, form), new_libraries.Choices()) == OTHERWISE


def test_the_last_step_says_what_will_happen_as_chosen(client, untidy):
    said = _text(_step(client, untidy, "library", new_library_pages.carried(OTHERWISE)).text)
    assert "2 categories, 3 packs." in said
    assert "Clean-up: Junk, Names Windows cannot open." in said
    assert "packs are renamed by 1 of the 12 rules" in said
    assert "Thumbnails: not drawn until you start the thumbnails" in said
    assert "These are the choices under New libraries in Settings" not in said


def test_monitoring_is_checked_for_the_chosen_folder(client, untidy, monkeypatch):
    monkeypatch.setattr(library_looks, "looks_here", lambda: True)
    page = _step(client, untidy, "monitoring").text
    assert "Can this folder be monitored?" in page and "✓ Can be monitored" in page
    assert not re.search(r'id="choice-monitored"[^>]*disabled', page)

    monkeypatch.setattr(share_address, "on_another_computer", lambda path: True)
    page = _step(client, untidy, "monitoring").text
    assert "✕ Cannot be monitored: this folder is on another machine" in page
    assert re.search(r'id="choice-monitored"[^>]*disabled', page)
    # The choice is kept, for another folder chosen on the last step.
    assert ("monitored", "on") in _fields(page, 'id="library-wizard"')


def test_a_read_only_share_is_said_before_the_choices_it_leaves_out(client, untidy, monkeypatch):
    monkeypatch.setattr(library_folders, "is_read_only", lambda path: True)
    chosen = new_library_pages.carried(OTHERWISE)
    for step in ("names", "cleanup"):
        page = _step(client, untidy, step, chosen).text
        assert "This share is read-only." in page
        boxes = re.findall(r'<input type="checkbox"[^>]*>', page[page.index('id="library-wizard"') :])
        assert boxes and all("disabled" in box for box in boxes)
        assert new_library_pages.chosen_in(_fields(page, 'id="library-wizard"'), new_libraries.Choices()) == OTHERWISE
    assert "This share is read-only." not in _step(client, untidy, "covers", chosen).text


def test_a_folder_that_is_gone_is_said_and_the_choices_stay(client, tmp_path, monkeypatch):
    monkeypatch.setattr(library_looks, "looks_here", lambda: True)
    chosen = new_library_pages.carried(OTHERWISE)
    for step in ("covers", "names", "cleanup", "monitoring"):
        assert _step(client, tmp_path / "Nowhere", step, chosen).status_code == 200
    page = _step(client, tmp_path / "Nowhere", "library", chosen).text
    assert "There is no folder at" in page and re.search(r"<button type=\"submit\" disabled>Add library", page)
    assert client.get(f"{WIZARD}?path=", follow_redirects=False).headers["location"] == "/admin/libraries/add"


def test_browse_comes_back_to_the_wizard_with_its_choices(client, untidy):
    page = _step(client, untidy, "library", new_library_pages.carried(OTHERWISE)).text
    browse = html.unescape(re.search(r'href="(/admin/folders[^"]+)"', page)[1])
    listed = client.get(browse).text
    choices = html.unescape(re.findall(r'name="choices" value="([^"]+)"', listed)[-1])
    r = _post(client, "/admin/libraries/add/check", path=str(untidy), choices=choices + "&step=names&evil=1")
    address = urlsplit(r.headers["location"])
    sent = dict(parse_qsl(address.query, keep_blank_values=True))
    assert address.path == WIZARD and not address.netloc and "evil" not in sent
    assert (sent["path"], sent["step"]) == (str(untidy), "library")
    assert new_library_pages.chosen_in(sent.items(), new_libraries.Choices()) == OTHERWISE


def test_only_an_admin_sees_the_wizard(client, untidy):
    client.cookies.clear()
    assert _step(client, untidy).status_code in (303, 401, 403) or "Log in" in _step(client, untidy).text


# --- adding ---


def test_the_library_is_added_as_chosen_and_settings_keep_theirs(client, untidy, tmp_path):
    before = _saved(client.config)
    page = _step(client, untidy, "library", new_library_pages.carried(OTHERWISE)).text
    r = _post(client, "/admin/libraries/add/all", **{
        name: value for name, value in _fields(page, 'action="/admin/libraries/add/all"') if name != "csrf_token"
    })
    assert r.status_code == 303
    _wait(client.app.state.import_jobs, timeout=30)

    library = _library(client.config, untidy)
    latest = _latest(client.config, library.id)
    assert latest["status"] == "finished" and latest["unattended"] == 1 and latest["ready_at"], latest["stages"]
    assert latest["cleanup_steps"] == "junk,windows_names" and library.thumbnails_held_at is not None
    # Renamed by the one rule, and the junk gone.
    assert _folders(untidy) == {"Vases/Dragon Vase", "Vases/TUG BOAT", "Toys/Cube"}
    assert not (untidy / "Toys" / "Cube" / "Thumbs.db").exists()
    assert len(_listed(client.config, library.id)) == 2
    assert pack_renames.rules_of(library) == {NameRule.UNDERSCORES} and library.modelless_packs == "delete"
    conn = _conn(client.config)
    try:
        assert library_db.library_schedule(conn, library.id).watched is False
        assert new_libraries.choices(conn) == new_libraries.Choices()
    finally:
        conn.close()
    assert _saved(client.config) == before
    # The next library is added as Settings has it.
    assert "Clean-up: off, nothing is changed." in _text(_page(client, tmp_path / "Other"))


def test_one_that_waits_in_the_line_keeps_its_own_choices(client, untidy):
    jobs = client.app.state.import_jobs
    client.app.state.library_line.stop()
    go_on = threading.Event()
    jobs.start("index", lambda cancel: str(go_on.wait(20)), payload=ForLibrary(OTHER, "Models"))
    try:
        _post(client, "/admin/libraries/add/all", path=str(untidy), **new_library_pages.carried(OTHERWISE))
        conn = _conn(client.config)
        try:
            (waiting,) = library_db.adding_line(conn)
        finally:
            conn.close()
        assert (waiting.draw_thumbnails, waiting.rename_packs, waiting.cleanup_steps) == (
            False, True, ("junk", "windows_names")
        )
    finally:
        go_on.set()
        _wait(jobs, timeout=30)


def test_what_refuses_the_press_is_said_in_the_wizard(client, untidy):
    chosen = new_library_pages.carried(OTHERWISE)
    lock = client.app.state.library_lock
    with lock.held_by(lib_lock.LIBRARY_CHANGE) as blocked_by:
        assert blocked_by is None
        r = _post(client, "/admin/libraries/add/all", path=str(untidy), **chosen)
    assert r.status_code == 200 and "Add a library with the wizard" in r.text
    assert 'class="name-cell-error"' in r.text and _library(client.config, untidy) is None
    assert new_library_pages.chosen_in(_fields(r.text, 'id="library-check"'), new_libraries.Choices()) == OTHERWISE

    unsorted = _files(untidy.parent / "Unsorted", "Dragon/vase.stl")
    r = _post(client, "/admin/libraries/add/all", path=str(unsorted), **chosen)
    assert "This folder is not sorted" in r.text and "Add a library with the wizard" in r.text
    # Its way to the folder above stays in the wizard.
    assert html.escape(new_library_pages.address(str(unsorted.parent), new_library_pages.LIBRARY, OTHERWISE)) in r.text
