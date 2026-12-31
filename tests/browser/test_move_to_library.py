"""*Move to library…* in a browser (webui/routes_pack_moves.py): the pop-up that
says what will happen as something is chosen or typed, the press, the task in the
top bar with its Pause, Stop and Resume, and the page of the move. What a plan
holds is tests/unit/test_plan_move.py's. Drawn at a desktop width.
"""

from __future__ import annotations

import os
import threading
from dataclasses import replace

import pytest

from omnichest3d import copying, library_db, library_folders, share_address
from omnichest3d.execution import content_index, plan_move
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.webui.app import create_app
from tests.browser.conftest import _serve, login, refresh_the_top_bar
from tests.unit.test_library_walks import _config, _pack
from tests.unit.test_pack_mover import _until

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


class Shop:
    """Two libraries of two disks, and a server over them whose copies wait
    until they are let through."""

    def __init__(self, tmp_path, monkeypatch) -> None:
        self.go = threading.Event()
        real = copying.copy_hashed

        def copy(source, target, *, cancel=None, **how):
            while not self.go.wait(0.01):
                if cancel is not None and cancel.is_set():
                    raise copying.CopyStopped
            return real(source, target, cancel=cancel, **how)

        monkeypatch.setattr(copying, "copy_hashed", copy)
        monkeypatch.setattr(share_address, "one_mount", lambda one, other: False)
        self.config = replace(_config(tmp_path, "Models", "Archive"), free_space_floor_gb=0.0)
        self.models, self.archive = tmp_path / "Models", tmp_path / "Archive"
        for name in ("Dragon Vase", "Orc", "Elf"):
            _pack(self.models, "Fantasy", name)
        _pack(self.models, "_UNSORTED", "Unfiled")
        _pack(self.models, "Beasts", "Boar")
        _pack(self.archive, "Fantasy", "Dragon Vase")
        reconcile_library(self.config)
        content_index.index_library(self.config)
        with library_db.connect(self.config.database_path) as conn:
            self.ids = {library.label: library.id for library in library_folders.folders(conn)}
        app = create_app(self.config)
        self.mover = app.state.pack_mover
        self.mover._every = 0.05
        self.base, self.stop = _serve(self.config, app)

    def pack(self, name: str) -> int:
        """The id of this pack of Models."""
        (folder,) = self.models.glob(f"*/{name}")
        with library_db.connect(self.config.database_path) as conn:
            return library_db.find_pack_by_stl_out_path(conn, str(folder))["id"]

    def move(self, *names: str) -> None:
        """These packs of Models, moved without the browser being told."""
        there = len(self.in_archive()) + len(names)
        packs = [(self.pack(name), None) for name in names]
        with library_db.connect(self.config.database_path) as conn:
            self.mover.ask(conn, packs, self.ids["Archive"])
        self.go.set()
        _until(lambda: len(self.in_archive()) == there and self.mover.progress is None)

    def in_archive(self) -> list[str]:
        return sorted(f"{pack.parent.name}/{pack.name}" for pack in self.archive.glob("*/*"))


@pytest.fixture
def shop(tmp_path, monkeypatch):
    shop = Shop(tmp_path, monkeypatch)
    yield shop
    shop.go.set()
    shop.stop()


@pytest.fixture
def page(browser, shop):
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    page.script_errors = []
    page.on("pageerror", lambda error: page.script_errors.append(str(error)))
    login(page, shop.base)
    yield page
    assert page.script_errors == []
    page.close()


def _open(page, shop, *names):
    """The pop-up for these packs of Models."""
    page.goto(f"{shop.base}/packs?view=list&sort=name")
    for name in names:
        page.locator(f'input.pack-select[value="{shop.pack(name)}"]').check()
    page.get_by_role("button", name="Move to library…").click()
    return page.locator(".modal-body")


def _panel(page):
    panel = page.locator("#activity-panel")
    if not panel.is_visible():
        page.locator("button.activity-button").click()
    return panel


def test_the_pop_up_answers_as_something_is_chosen_or_typed(page, shop):
    popup = _open(page, shop, "Orc", "Unfiled", "Elf")
    expect(page.locator(".modal-head")).to_contain_text("Move 3 packs to another library")
    # The only library they can go to is chosen.
    expect(popup.locator("select[name=to]")).to_have_value(str(shop.ids["Archive"]))
    expect(popup.locator(".pack-move-stays")).to_contain_text("Choose a category for the move")
    expect(popup.get_by_role("button", name="Move 2 packs")).to_be_enabled()

    popup.locator("select[name=category]").select_option("Beasts")
    expect(popup.locator(".pack-move-facts")).to_contain_text("New category folder")
    expect(popup.locator("#pack-move-end")).to_contain_text("Archive / Beasts")
    # A category for the move is one for the pack that had none.
    expect(popup.get_by_role("button", name="Move 3 packs")).to_be_enabled()
    expect(popup.locator(".pack-move-stays")).to_have_count(0)
    popup.locator("input[name=new_category]").press_sequentially("Fan")
    expect(popup.locator("#pack-move-end")).to_contain_text("Archive / Fan")
    expect(popup.locator("input[name=new_category]")).to_be_focused()
    popup.locator("input[name=new_category]").fill("a/b")
    expect(popup.locator(".error")).to_have_text("The category name cannot contain a slash.")
    page.get_by_text("Cancel").click()
    expect(popup).to_have_count(0)
    assert shop.in_archive() == ["Fantasy/Dragon Vase"]


class SlowShare:
    """The shares, whose every answer about a pack waits to be let through,
    and so does the list of a category."""

    def __init__(self, monkeypatch, archive) -> None:
        self.answers = threading.Semaphore(0)
        self.category = threading.Event()
        on_disk, listdir = plan_move._Planner._on_disk, os.listdir

        def slow(planner, row):
            assert self.answers.acquire(timeout=20)
            return on_disk(planner, row)

        def listed(path="."):
            if path == archive / "Fantasy":
                assert self.category.wait(20)
            return listdir(path)

        monkeypatch.setattr(plan_move._Planner, "_on_disk", slow)
        monkeypatch.setattr(os, "listdir", listed)

    def go(self) -> None:
        self.answers.release(1000)
        self.category.set()


@pytest.fixture
def share(shop, monkeypatch):
    share = SlowShare(monkeypatch, shop.archive)
    yield share
    share.go()


def test_the_pop_up_says_how_far_a_long_check_is(page, shop, share):
    popup = _open(page, shop, "Dragon Vase", "Orc", "Elf")
    # It is open before the check, and says what it waits for.
    line = popup.locator("[data-checking-line]")
    move = popup.locator(".confirm-actions button")
    expect(popup.locator("select[name=category]")).to_be_visible()
    expect(line).to_contain_text("Checking packs: 0/3")
    expect(move).to_be_disabled()
    share.answers.release(2)
    expect(line).to_contain_text("Checking packs: 2/3")
    expect(line.locator(".items-bar")).to_have_attribute("aria-valuenow", "66")
    share.answers.release(1)
    expect(line).to_contain_text("Checking the category “Fantasy” in “Archive”…")
    expect(line.locator(".items-bar")).not_to_have_attribute("aria-valuenow", "66")
    share.go()
    expect(popup.get_by_role("button", name="Move 3 packs")).to_be_enabled()
    expect(line).to_be_hidden()
    expect(popup.locator(".pack-move-names")).to_be_visible()


def test_another_choice_during_a_check_starts_the_check_again(page, shop, share):
    popup = _open(page, shop, "Orc", "Elf")
    line = popup.locator("[data-checking-line]")
    share.answers.release(1)
    expect(line).to_contain_text("Checking packs: 1/2")
    popup.locator("select[name=category]").select_option("Beasts")
    expect(line).to_contain_text("Checking packs: 0/2")
    share.go()
    expect(popup.locator("#pack-move-end")).to_contain_text("Archive / Beasts")
    expect(line).to_be_hidden()

    # What was said of the choice before is not there during the next check.
    share.category.clear()
    popup.locator("select[name=category]").select_option("Fantasy")
    expect(line).to_contain_text("Checking the category “Fantasy”")
    expect(popup.locator(".pack-move-facts")).to_be_hidden()
    expect(popup.locator(".confirm-actions button")).to_be_disabled()
    expect(popup.get_by_text("Cancel")).to_be_visible()
    share.go()
    expect(popup.locator("#pack-move-end")).to_contain_text("Archive / Fantasy")
    expect(popup.locator(".pack-move-facts")).to_be_visible()


def test_a_press_says_how_far_its_check_is_and_counts_once(page, shop, share):
    share.answers.release(2)
    share.category.set()
    popup = _open(page, shop, "Orc", "Elf")
    asked = []
    page.on("request", lambda one: asked.append(one.url) if one.method == "POST" else None)
    popup.get_by_role("button", name="Move 2 packs").click()
    expect(popup.locator("[data-checking-line]")).to_contain_text("Checking packs: 0/2")
    # The list of what moves stays, and nothing can be pressed again.
    expect(popup.locator(".pack-move-facts")).to_be_visible()
    expect(popup.get_by_text("Cancel")).to_be_hidden()
    page.keyboard.press("Enter")
    popup.locator(".confirm-actions button").dispatch_event("click")
    share.go()
    page.wait_for_url("**/packs?**")
    assert [url for url in asked if url.endswith("/admin/packs/library")] == [f"{shop.base}/admin/packs/library"]


def test_a_check_that_fails_is_said(page, shop, monkeypatch):
    page.route("**/admin/packs/library/check", lambda route: route.fulfill(status=500, body="no"))
    popup = _open(page, shop, "Orc")
    expect(popup.locator("[data-checking-line]")).to_contain_text("The packs could not be checked.")
    expect(popup.locator("[data-checking-line] .items-bar")).to_be_hidden()
    # Another choice asks again.
    page.unroute("**/admin/packs/library/check")
    popup.locator("select[name=category]").select_option("Beasts")
    expect(popup.get_by_role("button", name="Move 1 pack")).to_be_enabled()
    expect(popup.locator("[data-checking-line]")).to_be_hidden()


def test_a_taken_name_is_changed_in_its_box_or_left_out(page, shop):
    popup = _open(page, shop, "Dragon Vase", "Orc")
    popup.locator("select[name=to]").select_option(label="Archive")
    box = popup.locator("input[name=new_name]")
    expect(box).to_have_value("Dragon Vase (Models)")
    expect(popup.locator(".pack-move-names")).to_contain_text("The same files")

    box.fill("")
    expect(popup.locator("#pack-move-end .error")).to_have_text("Dragon Vase: The pack name cannot be empty.")
    expect(popup.locator("#pack-move-end button")).to_be_disabled()
    # Every letter lands: what is drawn again is never the box.
    box.press_sequentially("Dragon Vase, the second", delay=40)
    expect(popup.locator("#pack-move-end")).to_contain_text("Archive / Fantasy / Dragon Vase, the second")
    expect(box).to_be_focused()
    expect(box).to_have_value("Dragon Vase, the second")

    take = popup.locator("input[name=take]")
    take.uncheck()
    expect(popup.get_by_role("button", name="Move 1 pack")).to_be_enabled()
    take.check()
    expect(popup.get_by_role("button", name="Move 2 packs")).to_be_enabled()
    shop.go.set()
    popup.get_by_role("button", name="Move 2 packs").click()
    page.wait_for_url("**/packs?**")
    # The selection is spent.
    expect(page.locator("[data-selection-count]").first).to_have_text("0")
    panel = _panel(page)
    expect(panel).to_contain_text("Moved 2 of 2 packs.")
    assert shop.in_archive() == ["Fantasy/Dragon Vase", "Fantasy/Dragon Vase, the second", "Fantasy/Orc"]

    panel.get_by_role("button", name="Dismiss").click()
    expect(panel).to_have_text("Nothing is running.")


def test_a_move_is_paused_resumed_and_stopped_from_the_top_bar_and_its_page(page, shop):
    _open(page, shop, "Elf", "Orc").get_by_role("button", name="Move 2 packs").click()
    panel = _panel(page)
    expect(panel).to_contain_text("Moving 2 packs to “Archive”")
    panel.get_by_role("button", name="Pause").click()
    expect(panel).to_contain_text("Moving 2 packs to “Archive” is paused")
    expect(page.locator(".activity-dot.is-paused")).to_be_visible()

    # A second move waits in line, behind the paused one.
    page.goto(f"{shop.base}/packs/{shop.pack('Dragon Vase')}")
    page.get_by_role("link", name="Move to library…").click()
    page.get_by_role("button", name="Move 1 pack").click()
    expect(page.locator(".job-busy")).to_have_text("The pack will be moved to “Archive”.")
    panel = _panel(page)
    expect(panel).to_contain_text("Waiting in line")
    panel.get_by_role("link", name="Moving 1 pack to “Archive”").click()
    expect(page.locator("#pack-move [role=status]")).to_have_text("This move waits in line.")
    page.get_by_role("button", name="Remove").click()
    expect(page.locator("#pack-move")).to_contain_text("Moved 0 of 1 pack.")

    panel = _panel(page)
    panel.get_by_role("link", name="Moving 2 packs to “Archive” is paused").click()
    state = page.locator("#pack-move [role=status]")
    expect(state).to_have_text("This move is paused.")
    page.locator("#pack-move").get_by_role("button", name="Resume").click()
    expect(state).to_have_text("Copying “Elf”.")
    expect(page.locator("#pack-move h3")).to_have_text(["Being moved 1", "Waiting 1"])
    page.locator("#pack-move").get_by_role("button", name="Stop").click()
    # It asks for itself until the move is over.
    expect(state).to_contain_text("This move was stopped")
    expect(page.locator("#pack-move h3")).to_have_text(["Not moved 2"])
    expect(page.locator("#pack-move")).to_contain_text("The move was stopped.")
    assert shop.in_archive() == ["Fantasy/Dragon Vase"]


def _names(page) -> list[str]:
    return page.locator("#library [data-pack] a[href^='/packs/']").evaluate_all(
        "links => [...new Set(links.map(link => link.textContent.trim()).filter(Boolean))]"
    )


def _selected(page) -> list[str]:
    return page.evaluate("JSON.parse(sessionStorage.getItem('omnichest.selection') || '[]')")


def test_the_packs_of_a_move_leave_the_list_and_the_selection_at_the_press(page, shop):
    """And the next packs are moved at once, while the first are on their
    way: the pop-up knows nothing of the first any more."""
    for name in ("Spawn", "Daryl", "Alice"):
        _pack(shop.models, "_UNSORTED", name)
    reconcile_library(shop.config)
    content_index.index_library(shop.config)
    spawn, daryl = shop.pack("Spawn"), shop.pack("Daryl")
    page.goto(f"{shop.base}/packs?q=in:_UNSORTED&view=list")
    for name in ("Unfiled", "Alice"):
        page.locator(f'input.pack-select[value="{shop.pack(name)}"]').check()
    page.get_by_role("button", name="Move to library…").click()
    popup = page.locator(".modal-body")
    popup.locator("select[name=category]").select_option("Beasts")
    popup.get_by_role("button", name="Move 2 packs").click()
    page.wait_for_url("**/packs?**")
    # Nothing is copied yet.
    expect(page.locator("#library h2")).to_have_text("Packs (2)")
    assert sorted(_names(page)) == ["Daryl", "Spawn"]
    expect(page.locator("[data-selection-count]").first).to_have_text("0")

    for pack in (spawn, daryl):
        page.locator(f'input.pack-select[value="{pack}"]').check()
    page.get_by_role("button", name="Move to library…").click()
    popup.locator("select[name=category]").select_option("Beasts")
    expect(popup.get_by_role("button", name="Move 2 packs")).to_be_enabled()
    expect(popup.locator(".pack-move-stays")).to_have_count(0)
    popup.get_by_role("button", name="Move 2 packs").click()
    expect(page.locator("#library h2")).to_have_text("Packs (0)")
    shop.go.set()
    _until(lambda: len(shop.in_archive()) == 5)


def test_a_pack_that_arrives_and_one_that_stays_are_listed_by_themselves(page, shop):
    _open(page, shop, "Elf", "Orc").get_by_role("button", name="Move 2 packs").click()
    page.wait_for_url("**/packs?**")
    page.goto(f"{shop.base}/packs?q=library:Models&view=list&sort=name")
    expect(page.locator("#library h2")).to_have_text("Packs (3)")
    page.evaluate("window.sameLoad = true")
    # Stopped before anything has moved: both are where they were.
    panel = _panel(page)
    panel.get_by_role("button", name="Stop").click()
    expect(page.locator("#library h2")).to_have_text("Packs (5)", timeout=15_000)
    assert page.evaluate("window.sameLoad") is True

    page.goto(f"{shop.base}/packs?q=library:Archive&view=list")
    expect(page.locator("#library h2")).to_have_text("Packs (1)")
    page.evaluate("window.sameLoad = true")
    shop.move("Orc")
    refresh_the_top_bar(page, 1)
    expect(page.locator("#library h2")).to_have_text("Packs (2)")
    assert "Orc" in _names(page) and page.evaluate("window.sameLoad") is True
    assert "pages=" not in page.url


def test_the_selection_is_cleared_though_the_next_page_does_not_come(page, shop):
    popup = _open(page, shop, "Elf", "Orc")
    page.route("**/packs?*selection=clear*", lambda route: route.fulfill(status=204))
    popup.get_by_role("button", name="Move 2 packs").click()
    page.wait_for_function("!sessionStorage.getItem('omnichest.selection')")
    expect(page.locator("[data-selection-count]").first).to_have_text("0")


def test_a_pack_that_another_page_moves_leaves_the_selection(page, shop):
    page.goto(f"{shop.base}/packs?view=list&sort=name")
    for name in ("Elf", "Orc"):
        page.locator(f'input.pack-select[value="{shop.pack(name)}"]').check()
    elf = str(shop.pack("Elf"))
    shop.move("Orc")
    refresh_the_top_bar(page, 1)
    expect(page.locator("[data-selection-count]").first).to_have_text("1")
    assert _selected(page) == [elf]


def test_the_page_of_a_pack_that_has_moved_says_where_it_is(page, shop):
    page.goto(f"{shop.base}/packs/{shop.pack('Orc')}")
    page.get_by_role("link", name="Move to library…").click()
    page.get_by_role("button", name="Move 1 pack").click()
    expect(page.locator(".job-busy")).to_have_text("The pack will be moved to “Archive”.")
    expect(page.locator(".pack-library")).to_contain_text("Library: Models")
    page.evaluate("window.sameLoad = true")

    shop.go.set()
    expect(page.locator(".pack-library")).to_contain_text("Library: Archive", timeout=15_000)
    expect(page.locator(".job-busy")).to_have_count(0)
    assert page.evaluate("window.sameLoad") is True
    # What was drawn again works: back to the library the pack came from.
    page.get_by_role("link", name="Move to library…").click()
    expect(page.locator(".modal-body #pack-move-end")).to_contain_text("Models / Fantasy")


def test_the_page_of_another_pack_is_left_alone(page, shop):
    page.goto(f"{shop.base}/packs/{shop.pack('Elf')}")
    page.evaluate("document.getElementById('pack-place').drawnOnce = true")
    before = page.locator("#pack-place").get_attribute("data-packs-moved")
    shop.move("Orc")
    refresh_the_top_bar(page, 1)
    expect(page.locator("#pack-place")).not_to_have_attribute("data-packs-moved", before)
    assert page.evaluate("document.getElementById('pack-place').drawnOnce") is True


@pytest.fixture
def many(shop):
    """Ninety packs more: some four pages of the grid."""
    for number in range(90):
        _pack(shop.models, "Rows", f"Row {number:02}")
    reconcile_library(shop.config)
    content_index.index_library(shop.config)
    return shop


def test_the_list_keeps_the_place_and_the_selection_as_a_pack_leaves_it(page, many):
    page.goto(f"{many.base}/packs?q=library:Models&sort=name&view=grid")
    cards = page.locator("#library [data-pack]")
    for count in (48, 72):
        page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
        expect(cards).to_have_count(count)
    kept, leaving = many.pack("Row 40"), many.pack("Row 02")
    page.locator(f'[data-pack="{kept}"]').evaluate("card => window.scrollTo(0, card.offsetTop - 300)")
    page.locator(f'[data-pack="{kept}"] input.pack-select').check()
    top = "id => document.querySelector(`#library [data-pack='${id}']`).getBoundingClientRect().top"
    first = page.evaluate(
        "() => [...document.querySelectorAll('#library [data-pack]')]"
        ".find(card => card.getBoundingClientRect().bottom > 0).dataset.pack"
    )
    was = page.evaluate(top, first)

    many.move("Row 02")
    refresh_the_top_bar(page, 1)
    expect(page.locator(f'#library [data-pack="{leaving}"]')).to_have_count(0)
    assert page.evaluate(top, first) == pytest.approx(was, abs=2)
    assert cards.count() == 72
    expect(page.locator(f'[data-pack="{kept}"] input.pack-select')).to_be_checked()
    # The next page still comes as the list is scrolled.
    page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
    expect(cards).to_have_count(94)


def test_a_list_that_shows_the_same_packs_is_not_drawn_again(page, shop):
    page.goto(f"{shop.base}/packs?q=in:Beasts&view=list")
    row = "document.querySelector('#library .filter-row')"
    page.evaluate(f"{row}.drawnOnce = true")
    before = page.locator("#library .filter-row").get_attribute("data-packs-moved")
    shop.move("Orc")
    refresh_the_top_bar(page, 1)
    expect(page.locator("#library .filter-row")).not_to_have_attribute("data-packs-moved", before)
    assert page.evaluate(f"{row}.drawnOnce") is True

    # A pack that comes to the list is drawn, though none on it moved.
    page.goto(f"{shop.base}/packs?q=library:Archive&view=list")
    assert "Elf" not in _names(page)
    shop.move("Elf")
    refresh_the_top_bar(page, 1)
    expect(page.locator("#library h2")).to_have_text("Packs (3)")
    assert "Elf" in _names(page)


def test_the_list_waits_for_a_pop_up_and_for_the_search_box(page, shop):
    popup = _open(page, shop, "Elf")
    expect(popup.locator("#pack-move-end")).to_contain_text("Archive / Fantasy")
    page.evaluate("document.querySelector('#library .filter-row').drawnOnce = true")
    drawn_once = "document.querySelector('#library .filter-row').drawnOnce"
    shop.move("Orc")
    refresh_the_top_bar(page, 2)
    assert page.evaluate(drawn_once) is True
    expect(popup).to_be_visible()
    page.get_by_text("Cancel").click()
    page.wait_for_function(f"!{drawn_once}")

    # Letters being typed are searched for, not written over.
    page.evaluate("document.querySelector('#library .filter-row').drawnOnce = true")
    shop.move("Boar")
    box = page.locator(".search-bar input[name=q]")
    box.evaluate("box => { box.value = 'drag'; }")
    refresh_the_top_bar(page, 2)
    assert page.evaluate(drawn_once) is True and box.input_value() == "drag"
    box.press("End")
    box.press_sequentially("on")
    expect(page.locator("#library h2")).to_have_text("Packs (2)")
    expect(box).to_have_value("dragon")


# --- whole categories ---


def _check(page, *names) -> None:
    for name in names:
        page.get_by_label(f"Select {name}", exact=True).check()


def _numbers(page) -> dict[str, list[str]]:
    rows = page.locator(".cat-table tbody tr")
    return {row.locator("td").nth(1).inner_text(): row.locator("td.num").all_inner_texts() for row in rows.all()}


def test_a_category_moves_from_the_categories_page_and_the_page_follows(page, shop):
    _pack(shop.models, "Beasts", "New Bear")
    page.goto(f"{shop.base}/admin/categories")
    move, said = page.locator("#move-categories"), page.locator("#ticked-categories")
    expect(move).to_be_disabled()
    expect(said).to_contain_text("Select one or more categories to move to another library, or two or more to merge.")
    _check(page, "Beasts")
    expect(said).to_have_text("1 category selected, 1 pack. Select one more to merge.")
    expect(page.get_by_role("button", name="Merge…")).to_be_disabled()
    move.click()

    popup = page.locator(".modal-body")
    expect(page.locator(".modal-head")).to_contain_text("Move “Beasts” to another library")
    expect(popup.locator("select[name=to]")).to_have_value(str(shop.ids["Archive"]))
    expect(popup).to_contain_text("1 folder is not in the library yet.")
    expect(popup).to_contain_text("The folder of “Beasts” will be removed from “Models” when the folder is empty.")
    popup.get_by_role("button", name="Move 2 packs").click()
    expect(popup).to_have_count(0)
    expect(page.get_by_label("Select Beasts", exact=True)).to_have_count(0)
    # Set on the page as drawn: a new page would not have it.
    page.evaluate("window.sameCategoriesPage = true")

    # Another waits its turn; what needs every library alone is greyed out.
    refresh_the_top_bar(page, 1)
    expect(page.get_by_role("link", name="Rename Fantasy")).to_have_attribute("aria-disabled", "true")
    _check(page, "Fantasy")
    expect(move).to_be_enabled()
    move.click()
    popup.locator("select[name=to]").select_option(label="Archive")
    expect(popup).to_contain_text("Another move is in line.")
    popup.get_by_text("Cancel").click()

    shop.go.set()
    # The numbers follow by themselves, and what is checked stays so.
    expect(page.get_by_label("Select Beasts", exact=True)).to_have_count(1, timeout=20_000)
    _until(lambda: _numbers(page)["Beasts"] == ["2", "0", "2"])
    expect(page.get_by_label("Select Fantasy", exact=True)).to_be_checked()
    assert page.evaluate("window.sameCategoriesPage") is True
    assert not (shop.models / "Beasts").exists() and "Beasts/New Bear" in shop.in_archive()


def test_the_libraries_that_have_a_category_have_their_boxes(page, shop, tmp_path):
    third = tmp_path / "Third"
    _pack(third, "Fantasy", "Troll")
    with library_db.connect(shop.config.database_path) as conn:
        library_folders.add(conn, shop.config, str(third), user_id=None)
    reconcile_library(shop.config)
    page.goto(f"{shop.base}/admin/categories")
    _check(page, "Fantasy")
    page.locator("#move-categories").click()
    popup = page.locator(".modal-body")
    boxes = popup.locator(".pack-move-from input[type=checkbox]")
    expect(boxes).to_have_count(0)
    expect(popup.get_by_role("button", name="Move", exact=True)).to_be_visible()
    popup.locator("select[name=to]").select_option(label="Archive")
    expect(popup.get_by_role("button", name="Move 4 packs")).to_be_enabled()
    expect(boxes).to_have_count(2)

    models = boxes.and_(popup.get_by_label("Models"))
    models.uncheck()
    expect(popup.get_by_role("button", name="Move 1 pack")).to_be_enabled()
    expect(models).to_be_focused()
    expect(models).not_to_be_checked()
    # Kept as something else is chosen.
    popup.locator("select[name=category]").select_option("Beasts")
    expect(popup.locator("#pack-move-end")).to_contain_text("Archive / Beasts")
    expect(models).not_to_be_checked()
    boxes.and_(popup.get_by_label("Third")).uncheck()
    expect(popup).to_contain_text("Check one library or more.")
    models.check()
    expect(popup.get_by_role("button", name="Move 3 packs")).to_be_enabled()
