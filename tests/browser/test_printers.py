"""The Printers page in a browser (webui/routes_printers.py): its cards load and are drawn
again by themselves, a card's (i) opens under the pointer, an area stays folded, the search
and the switches redraw the printers in place, the List's ticks outlast a redraw, and the
pop-ups and the boxes of a printer's own page do what they say. What is drawn is
tests/unit/test_webui_printers.py's. No printer is asked: a made-up reading stands in for
each. Drawn at a desktop width.
"""

from __future__ import annotations

import re
import time

import pytest

from tests.browser.conftest import _config, _serve, login
from omnichest3d import library_db, moonraker
from omnichest3d.webui import printer_glance
from omnichest3d.webui.app import create_app
from omnichest3d.webui.printer_glance import PrinterGlance, Reading

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


class _Printers:
    """What each printer answers, by its name."""

    def __init__(self) -> None:
        self.progress = {"V-Core": 0.25}
        #: How long each takes to answer.
        self.seconds = 0.0

    def add(self, name: str, area: str) -> None:
        """A printer added elsewhere, while the page is open."""
        conn = library_db.connect(self.config.config_path)
        library_db.add_printer(conn, name, "fdm", area=area)
        conn.close()

    def retire(self, name: str) -> None:
        conn = library_db.connect(self.config.config_path)
        printer = next(p for p in library_db.list_printers(conn) if p["name"] == name)
        library_db.set_printer_status(conn, printer["id"], library_db.RETIRED)
        conn.close()

    def read(self, printer) -> Reading:
        time.sleep(self.seconds)
        if printer["name"] not in self.progress:
            return Reading(moonraker.PrinterStatus(klippy_state="ready", state="standby", extruder=(24.0, 0.0)))
        return Reading(
            moonraker.PrinterStatus(
                klippy_state="ready", state="printing", filename="Vases/rose.gcode",
                progress=self.progress[printer["name"]], print_seconds=600.0,
            )
        )


@pytest.fixture
def printers_server(tmp_path, monkeypatch):
    answers = _Printers()
    monkeypatch.setattr(printer_glance, "_read", answers.read)
    monkeypatch.setattr(moonraker, "fetch_file_estimate", lambda *_, **__: None)
    config = answers.config = _config(tmp_path)
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    for name, area, url in (
        ("V-Core", "Workshop", "http://192.0.2.1"),
        ("V-Minion", "Workshop", "http://192.0.2.2"),
        ("Saturn", "Cellar", None),
    ):
        printer_id = library_db.add_printer(conn, name, "fdm", area=area)
        if url:
            library_db.set_printer_moonraker(conn, printer_id, url=url)
    library_db.write_print_runs(
        conn,
        1,
        [
            library_db.PrintRun(
                f"{n:06X}", f"2026-{1 + n // 28:02}-{1 + n % 28:02}T10:00:00+00:00", f"Vases/rose{n}.gcode",
                "completed", None, 60.0, None, None,
            )
            for n in range(230)
        ],
    )
    conn.close()
    app = answers.app = create_app(config)
    # A clock that leaps at every look, so every redraw asks again. No
    # history is read of these printers but where a test has one read.
    app.state.printer_glance = PrinterGlance(clock=iter(range(0, 10**9, 100)).__next__)
    base, stop = _serve(config, app)
    yield base, answers
    stop()


@pytest.fixture
def page(browser, printers_server):
    base, answers = printers_server
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    page.script_errors = []
    page.answers = answers
    page.on("pageerror", lambda error: page.script_errors.append(str(error)))
    login(page, base)
    page.goto(f"{base}/printers")
    yield page
    assert page.script_errors == []
    page.close()


def _card(page, name):
    return page.locator(".printer-card", has=page.get_by_role("link", name=name, exact=True))


def _draw_again(page):
    """The cards' own poll, now."""
    page.evaluate(
        "() => htmx.ajax('GET', document.getElementById('printer-cards').getAttribute('hx-get'),"
        " { source: '#printer-cards', target: '#printer-cards', swap: 'outerHTML' })"
    )


def _box(page):
    return page.locator('.search-bar input[name="q"]')


def _shown(page):
    return page.locator(".printer-groups .printer-card-name, .printer-list .is-name a")


def _switch(page, name):
    return page.locator(".printer-drawn .chip", has_text=name)


def test_the_cards_load_by_themselves_and_are_drawn_again(page):
    asked = []
    page.on("request", lambda request: "/printers/cards" in request.url and asked.append(request.url))
    page.reload()
    card = _card(page, "V-Core")
    expect(card.locator(".printer-card-state")).to_have_text("25%30m")
    expect(_card(page, "V-Minion").locator(".printer-card-state")).to_have_text("Ready")
    expect(_card(page, "Saturn").locator(".printer-card-state")).to_have_text("No live status")
    # Asked once as the page opens, then on its interval alone.
    page.wait_for_timeout(1500)
    assert len(asked) == 1

    page.answers.progress["V-Core"] = 0.5
    _draw_again(page)

    expect(card.locator(".printer-card-state")).to_have_text("50%10m")


def test_a_box_opened_before_the_printers_have_answered_is_left_alone(page):
    """The cards' first answer was put in whole, with the boxes above
    them: a list opened in that second closed, or its choice was lost."""
    page.answers.seconds = 0.5
    page.evaluate("sessionStorage.clear()")
    page.reload()
    page.evaluate("document.getElementById('printers-group').opened = true")
    expect(_card(page, "V-Core").locator(".printer-card-state")).to_have_text("25%30m")

    assert page.evaluate("document.getElementById('printers-group').opened") is True
    page.answers.seconds = 0.0
    page.select_option("#printers-group", "state")
    expect(page.locator("details.printer-group summary").first).to_contain_text("Printing")


def test_the_i_opens_under_the_pointer_and_stays_while_the_pointer_is_on_it(page):
    expect(_card(page, "V-Core").locator(".printer-card-state")).to_have_text("25%30m")
    about = page.locator("#printer-about")
    expect(about).to_be_hidden()

    _card(page, "V-Core").locator(".printer-about-mark").hover()

    expect(about).to_be_visible()
    expect(about.locator(".printer-about-name")).to_have_text("V-Core")
    expect(about.locator(".printer-last tr")).to_have_count(5)
    expect(about).to_contain_text("rose.gcode")
    box = about.bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= 1280 and box["y"] + box["height"] <= 800
    # The cards are drawn again under it, and the pointer goes onto it.
    page.answers.progress["V-Core"] = 0.5
    _draw_again(page)
    expect(_card(page, "V-Core").locator(".printer-card-state")).to_have_text("50%10m")
    about.locator("h4").hover()
    page.wait_for_timeout(400)
    expect(about).to_be_visible()

    page.mouse.move(1270, 790)
    expect(about).to_be_hidden()
    # The one beside it, at once, and Escape.
    _card(page, "V-Core").locator(".printer-about-mark").hover()
    expect(about.locator(".printer-about-name")).to_have_text("V-Core")
    _card(page, "V-Minion").locator(".printer-about-mark").focus()
    expect(about.locator(".printer-about-name")).to_have_text("V-Minion")
    page.keyboard.press("Escape")
    expect(about).to_be_hidden()


def test_the_whole_card_opens_the_printers_page(page):
    card = _card(page, "V-Minion")
    box = card.bounding_box()
    # Not its i, which opens what it shows and no page.
    card.locator(".printer-about-mark").click()
    expect(page.locator("#printer-about")).to_be_visible()
    assert page.url.endswith("/printers")

    page.mouse.move(1270, 790)
    expect(page.locator("#printer-about")).to_be_hidden()
    page.mouse.click(box["x"] + box["width"] - 12, box["y"] + box["height"] - 8)

    expect(page.locator("h2")).to_have_text("Printers / V-Minion")
    expect(page.locator("#printer-live .printer-state")).to_have_text("Ready")


def test_a_folded_area_stays_folded(page):
    """Through a redraw of every card, which a printer added brings, and
    when the page is come back to."""
    workshop = page.locator('details[data-fold="place Workshop"]')
    expect(_card(page, "V-Minion").locator(".printer-card-state")).to_have_text("Ready")
    workshop.locator("summary").click()
    expect(_card(page, "V-Core")).to_be_hidden()

    page.answers.add("Attic One", "Attic")
    _draw_again(page)
    expect(_card(page, "Attic One")).to_be_visible()
    expect(_card(page, "V-Core")).to_be_hidden()
    page.reload()
    expect(_card(page, "Saturn")).to_be_visible()
    expect(_card(page, "V-Core")).to_be_hidden()

    workshop.locator("summary").click()
    expect(_card(page, "V-Core")).to_be_visible()
    page.wait_for_function("() => sessionStorage.getItem('printers-folded') === '[]'")
    page.reload()
    expect(_card(page, "V-Core")).to_be_visible()


def test_the_retired_printers_stay_open_while_the_page_is_drawn_again(page):
    page.answers.retire("V-Minion")
    page.reload()
    retired = page.locator("#retired-printers")
    expect(_card(page, "V-Minion")).to_be_hidden()
    retired.locator("summary").click()
    expect(_card(page, "V-Minion")).to_be_visible()

    page.answers.add("Attic One", "Attic")
    _draw_again(page)
    expect(_card(page, "Attic One")).to_be_visible()
    expect(_card(page, "V-Minion")).to_be_visible()
    _box(page).press_sequentially("v", delay=10)
    expect(page).to_have_url(re.compile(r"q=v$"))
    expect(_card(page, "Attic One")).to_have_count(0)
    expect(_card(page, "V-Minion")).to_be_visible()


def test_typing_finds_printers_and_keeps_the_box_and_the_poll_keeps_the_search(page):
    expect(_card(page, "V-Minion").locator(".printer-card-state")).to_have_text("Ready")

    _box(page).press_sequentially("area:workshop v-", delay=10)

    expect(_shown(page)).to_have_text(["V-Core", "V-Minion"])
    expect(page).to_have_url(re.compile(r"q=area%3Aworkshop%20v-$"))
    expect(_box(page)).to_be_focused()
    # The filters came with the answer: Area shows what the box holds.
    expect(page.locator("#printer-area-select option:checked")).to_have_text("Workshop (2)")
    page.answers.add("V-King", "Workshop")
    page.answers.add("V-Attic", "Attic")
    _draw_again(page)
    expect(_shown(page)).to_have_text(["V-Core", "V-King", "V-Minion"])
    expect(_box(page)).to_have_value("area:workshop v-")

    page.select_option("#printer-area-select", "")
    expect(_box(page)).to_have_value("v-")
    expect(_shown(page)).to_have_count(4)
    page.go_back()
    expect(_box(page)).to_have_value("area:workshop v-")
    expect(_shown(page)).to_have_count(3)


def test_a_search_typed_while_the_printers_are_asked_is_drawn(page):
    """The cards' first answer puts in a new element. Coming while a search
    was on its way, it left that search drawn into the old one, and so not
    at all."""
    page.answers.seconds = 0.8
    held = []
    page.route(re.compile(r"/printers\?q="), lambda route: held.append(route))
    page.reload(wait_until="commit")
    _box(page).press_sequentially("v-core", delay=1)
    while not held:
        page.wait_for_timeout(20)

    page.wait_for_timeout(1200)  # the cards' answer would be here by now
    held[0].continue_()

    expect(page).to_have_url(re.compile(r"q=v-core$"))
    expect(_shown(page)).to_have_text(["V-Core"])
    expect(_card(page, "V-Core").locator(".printer-card-state")).to_have_text("25%30m")
    expect(_box(page)).to_have_value("v-core")


def test_the_polls_answer_leaves_what_is_being_typed(page):
    expect(_card(page, "V-Minion").locator(".printer-card-state")).to_have_text("Ready")
    # Typed and not yet sent, which a key let go does.
    _box(page).fill("satu")
    # An answer the page cannot place part by part puts in a whole new
    # element, as the first one does.
    page.evaluate(
        """() => {
          const cards = document.getElementById('printer-cards');
          cards.appendChild(document.createElement('p')).id = 'of-the-old-element';
        }"""
    )
    _draw_again(page)
    expect(page.locator("#of-the-old-element")).to_have_count(0)

    expect(_box(page)).to_have_value("satu")


def test_back_puts_the_earlier_search_back_and_the_page_goes_on_working(page):
    _box(page).press_sequentially("v-", delay=10)
    expect(_shown(page)).to_have_count(2)
    _box(page).press_sequentially("core", delay=10)
    expect(_shown(page)).to_have_text(["V-Core"])
    expect(page).to_have_url(re.compile(r"q=v-core$"))

    page.go_back()

    expect(page).to_have_url(re.compile(r"q=v-$"))
    expect(_box(page)).to_have_value("v-")
    expect(_shown(page)).to_have_count(2)
    asked = []
    page.on("request", lambda request: asked.append(request.url) if request.url.endswith("/about") else None)
    _card(page, "V-Core").locator(".printer-about-mark").hover()
    expect(page.locator("#printer-about .printer-about-name")).to_have_text("V-Core")
    assert len(asked) == 1


def test_a_state_is_pressed_to_see_only_its_printers(page):
    states = page.locator(".printer-states .chip")
    expect(states).to_have_text(["All 3", "Printing 1", "Ready 1", "No live status 1"])

    states.filter(has_text="Ready").click()

    expect(_box(page)).to_have_value("state:ready")
    expect(_shown(page)).to_have_text(["V-Minion"])
    expect(page.locator(".printer-states .chip.is-on")).to_have_text("Ready 1")
    # It starts to print, and goes by itself.
    page.answers.progress["V-Minion"] = 0.1
    _draw_again(page)
    expect(page.locator(".printer-groups")).to_have_text("No printer matches.")
    expect(states).to_have_text(["All 3", "Printing 2", "Ready 0", "No live status 1"])
    states.filter(has_text="All").click()
    expect(_shown(page)).to_have_count(3)


def test_how_the_page_is_drawn_is_switched_in_place_and_kept(page):
    """Cards or the List, the grouping, and the time left or the hour it
    ends: none of them is in the address."""
    expect(_card(page, "V-Core").locator(".printer-card-state")).to_have_text("25%30m")
    page.evaluate("window.samePrintersPage = true")
    address = page.url

    _switch(page, "ETA").click()
    expect(_card(page, "V-Core").locator(".printer-card-state")).to_have_text(re.compile(r"^25%.*\d:\d\d"))
    expect(_card(page, "V-Core").locator("time")).not_to_contain_text("UTC")
    page.select_option("#printers-group", "state")
    expect(page.locator("details.printer-group summary")).to_have_text(
        [re.compile("Printing"), re.compile("Ready"), re.compile("No live status")]
    )
    _switch(page, "List").click()
    expect(page.locator(".printer-list-row")).to_have_count(3)
    expect(page.locator(".printer-list-group")).to_have_count(3)
    assert page.url == address and page.evaluate("window.samePrintersPage") is True

    page.reload()
    expect(page.locator(".printer-list-group th").first).to_have_text(re.compile("Printing"))
    expect(page.locator(".printer-drawn .chip.is-on")).to_have_text(["List", "ETA"])
    page.get_by_role("link", name="Printer ↑").click()
    expect(page).to_have_url(re.compile(r"sort=-name$"))


def test_back_to_a_page_drawn_another_way_reads_it_again(page):
    _box(page).press_sequentially("v-", delay=10)
    expect(page).to_have_url(re.compile(r"q=v-$"))
    _switch(page, "List").click()
    expect(page.locator(".printer-list-row")).to_have_count(2)

    page.go_back()

    expect(page).to_have_url(re.compile(r"/printers$"))
    expect(page.locator(".printer-list-row")).to_have_count(3)
    expect(_box(page)).to_have_value("")


def _tick(page, name):
    return page.get_by_role("checkbox", name=f"Select {name}", exact=True)


def test_several_printers_are_ticked_and_changed(page):
    """The ticks outlast the poll's redraw and another search, and are let
    go of once they were changed."""
    _switch(page, "List").click()
    bar = page.locator(".printer-ticked")
    expect(bar.get_by_role("button", name="Change…")).to_be_disabled()
    expect(bar.locator(".meta")).to_have_text("Select printers to change several at once.")

    _tick(page, "all of Workshop").check()
    expect(_tick(page, "V-Core")).to_be_checked()
    _tick(page, "V-Core").uncheck()
    assert _tick(page, "all of Workshop").evaluate("box => box.indeterminate") is True
    _tick(page, "Saturn").check()
    expect(bar.locator(".meta")).to_have_text("2 printers selected.")
    page.answers.progress["V-Minion"] = 0.1
    page.answers.add("Attic One", "Attic")
    _draw_again(page)
    expect(_tick(page, "Attic One")).not_to_be_checked()
    expect(_tick(page, "V-Minion")).to_be_checked()
    expect(bar.locator(".meta")).to_have_text("2 printers selected.")
    _box(page).press_sequentially("v-", delay=10)
    expect(bar.locator(".meta")).to_have_text("2 printers selected, 1 not shown here.")

    bar.get_by_role("button", name="Change…").click()
    popup = page.locator(".modal")
    expect(popup.locator("li")).to_have_text(["Saturn", "V-Minion"])
    expect(popup).to_contain_text("Change 2 printers")
    expect(popup.locator("[name=area]")).to_be_focused()
    expect(popup.locator("[name=area]")).to_have_attribute("placeholder", "several")
    popup.get_by_role("button", name="Change 2 printers").click()
    expect(popup.locator(".error")).to_have_text("Every box is empty, so nothing would change.")
    popup.locator("[name=area]").fill("Attic")
    popup.get_by_role("button", name="Change 2 printers").click()

    expect(page.locator(".job-busy")).to_have_text("2 printers are changed.")
    expect(_box(page)).to_have_value("v-")
    expect(bar.locator(".meta")).to_have_text("Select printers to change several at once.")
    expect(_tick(page, "V-Minion")).not_to_be_checked()
    expect(page.locator(".printer-list-group th")).to_have_text([re.compile("^Attic"), re.compile("^Workshop")])


def test_several_printers_are_retired(page):
    _switch(page, "List").click()
    _tick(page, "Saturn").check()
    _tick(page, "V-Core").check()
    page.get_by_text("Deselect all").click()
    expect(_tick(page, "Saturn")).not_to_be_checked()
    _tick(page, "Saturn").check()
    _tick(page, "V-Core").check()

    page.locator(".printer-ticked").get_by_role("button", name="Retire…").click()
    popup = page.locator(".modal")
    expect(popup.locator("li")).to_have_text(["Saturn", "V-Core"])
    popup.get_by_role("button", name="Retire 2 printers").click()

    expect(page.locator(".job-busy")).to_have_text("2 printers are retired.")
    expect(page.locator(".printer-list .is-name")).to_have_text(["V-Minion"])
    expect(page.locator("#retired-printers summary")).to_contain_text("2")


def test_the_list_fits_a_1280_px_window(page):
    _switch(page, "List").click()
    expect(page.locator(".printer-list-row")).to_have_count(3)
    assert page.evaluate("document.documentElement.scrollWidth") <= 1280


def test_a_printer_is_added_in_its_pop_up(page):
    """A refused one is told so in the pop-up, with what was typed."""
    page.get_by_role("link", name="Add printer…").click()
    form = page.locator(".printer-add")
    expect(form.locator("[name=name]")).to_be_focused()
    form.locator("[name=name]").fill("V-Core")
    form.locator("[name=area]").fill("Cellar")
    form.locator("[name=moonraker_key]").fill("a key")
    form.get_by_role("button", name="Add printer").click()

    expect(form.locator(".error")).to_have_text("There is already a printer called V-Core.")
    expect(form.locator("[name=area]")).to_have_value("Cellar")
    expect(form.locator("[name=moonraker_key]")).to_have_value("")
    form.locator("[name=name]").fill("Voron")
    form.get_by_role("button", name="Add printer").click()

    expect(page.locator(".job-busy")).to_have_text("Voron is added.")
    expect(page.locator(".modal")).to_have_count(0)
    cellar = page.locator('details[data-fold="place Cellar"]')
    expect(cellar.locator(".printer-card-name")).to_have_text(["Saturn", "Voron"])


def test_a_setting_turned_off_by_its_tick_box_gets_its_number_back(page):
    """The number is greyed while the box is unticked, and comes back with
    the tick."""
    base = page.url.removesuffix("/printers")
    page.goto(f"{base}/admin/settings")
    row = page.locator("#setting-download-wait")
    tick, number = row.get_by_role("checkbox"), row.get_by_role("textbox")
    with page.expect_response("**/admin/settings/download-wait"):
        number.fill("7")
        number.press("Enter")

    tick.uncheck()
    expect(number).to_be_disabled()
    expect(number).to_have_value("7")
    tick.check()
    expect(number).to_be_enabled()
    expect(number).to_have_value("7")
    page.reload()
    expect(tick).to_be_checked()
    expect(number).to_have_value("7")


def test_a_technology_ticked_on_settings_is_offered_for_a_printer(page):
    """Each tick saves its row in place, and the last cannot be
    unticked."""
    base = page.url.removesuffix("/printers")
    page.goto(f"{base}/admin/settings")
    row = page.locator("#setting-printer-technologies")
    expect(row.locator(".setting-source")).to_have_count(0)

    with page.expect_response("**/admin/settings/printer-technologies"):
        row.get_by_role("checkbox", name="Laser", exact=True).check()
    expect(row.get_by_role("checkbox", name="Laser", exact=True)).to_be_checked()
    for name in ("FDM", "Resin"):
        row.get_by_role("checkbox", name=name, exact=True).uncheck()
        expect(row.get_by_role("checkbox", name=name, exact=True)).not_to_be_checked()
    expect(row.locator(".setting-effect")).to_have_text("FDM is not offered, but 3 printers still have it.")
    row.get_by_role("checkbox", name="Laser", exact=True).uncheck()

    expect(row.locator("[role=alert]")).to_have_text("Keep at least one checked: a printer needs a technology.")
    expect(row.get_by_role("checkbox", name="Laser", exact=True)).to_be_checked()
    assert page.evaluate("document.documentElement.scrollWidth") <= 1280

    page.goto(f"{base}/printers")
    page.get_by_role("link", name="Add printer…").click()
    expect(page.locator(".printer-add [name=printer_type] option")).to_have_text(["Laser"])


def test_a_box_saves_itself_and_the_live_panel_follows_the_address(page):
    _card(page, "Saturn").get_by_role("link", name="Saturn").click()
    expect(page.locator("#printer-live")).to_contain_text("No Moonraker address.")
    page.get_by_role("link", name="Edit…").click()
    page.evaluate("window.samePrinterPage = true")

    name = page.locator("#printer-name input[name=name]")
    expect(name).to_have_value("Saturn")
    name.fill("Saturn 4")
    name.press("Tab")
    expect(page.locator("#printer-title")).to_have_text("Saturn 4")
    address = page.locator("#printer-moonraker-url input[name=url]")
    address.fill("192.0.2.3")
    address.press("Tab")
    expect(address).to_have_value("http://192.0.2.3")
    expect(page.locator("#printer-live .printer-state")).to_have_text("Ready")
    assert page.evaluate("window.samePrinterPage") is True

    page.get_by_role("link", name="Done").click()
    expect(page.locator("h2")).to_have_text("Printers / Saturn 4")
    expect(page.locator(".printer-facts")).to_contain_text("Cellar, rack 1")


def test_a_printer_is_retired_used_again_and_deleted(page):
    _card(page, "Saturn").get_by_role("link", name="Saturn").click()
    page.get_by_role("link", name="Retire…").click()
    page.locator(".modal").get_by_role("button", name="Retire").click()
    expect(page.locator("h2")).to_have_text("Printers / Saturn retired")
    page.get_by_role("link", name="Printers", exact=True).first.click()
    expect(_card(page, "Saturn")).to_be_hidden()
    page.locator("#retired-printers summary").click()
    _card(page, "Saturn").get_by_role("link", name="Saturn").click()
    page.get_by_role("link", name="Use again…").click()
    page.locator(".modal").get_by_role("button", name="Use again").click()
    expect(page.locator("h2")).to_have_text("Printers / Saturn")

    page.get_by_role("link", name="Delete…").click()
    page.locator(".modal").get_by_role("link", name="Cancel").click()
    expect(page.locator(".modal")).to_have_count(0)
    page.get_by_role("link", name="Delete…").click()
    page.locator(".modal").get_by_role("button", name="Delete").click()

    expect(page.locator(".job-busy")).to_have_text("Saturn is deleted.")
    expect(page.locator(".printer-card-name")).to_have_text(["V-Core", "V-Minion"])


def test_all_the_prints_load_as_the_page_is_scrolled(page):
    _card(page, "V-Core").get_by_role("link", name="V-Core").click()
    rows = page.locator(".print-runs tbody tr:not(.scroll-more-row)")
    expect(rows).to_have_count(100)

    for shown in (200, 230):
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        expect(rows).to_have_count(shown)

    files = page.locator(".print-runs tbody .path-cell:nth-child(2)").all_inner_texts()
    assert len(set(files)) == 230 and files[0].startswith("rose229") and files[-1].startswith("rose0")
    assert page.evaluate("document.documentElement.scrollWidth") <= 1280


def test_a_print_that_ends_appears_on_the_printers_page_by_itself(page, monkeypatch):
    """The page is open while the print goes on and ends; its history is
    read, and the page draws the prints again, where whoever scrolled
    down them was."""
    ended = {
        "job_id": "0000FF", "filename": "Vases/rose.gcode", "status": "completed",
        "start_time": 1_790_000_000.0, "end_time": 1_790_000_900.0, "print_duration": 900.0,
    }
    monkeypatch.setattr(moonraker, "fetch_server_info", lambda *_, **__: {"components": ["history"]})
    monkeypatch.setattr(moonraker, "fetch_history", lambda *_, **__: [ended])
    histories = page.answers.app.state.printer_histories
    page.answers.app.state.printer_glance = PrinterGlance(
        clock=iter(range(0, 10**9, 100)).__next__, on_reading=histories.seen
    )
    _card(page, "V-Core").get_by_role("link", name="V-Core").click()
    rows = page.locator("#printer-prints tbody tr:not(.scroll-more-row)")
    # Its first answer has the history read: the print is there at once.
    expect(page.locator("#printer-prints")).to_contain_text("231 recorded prints", timeout=15_000)
    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    expect(rows).to_have_count(200)
    reading = rows.nth(150)
    reading.scroll_into_view_if_needed()
    was = reading.locator(".path-cell").first.inner_text(), page.evaluate("window.scrollY")

    ended["job_id"], ended["start_time"] = "000100", 1_790_001_000.0
    page.answers.progress.clear()  # the print ends

    expect(page.locator("#printer-live")).to_contain_text("Ready", timeout=15_000)
    expect(page.locator("#printer-prints")).to_contain_text("232 recorded prints", timeout=20_000)
    expect(rows).to_have_count(200)
    # As far down as before, but for the live panel above, shorter without
    # its print.
    assert abs(page.evaluate("window.scrollY") - was[1]) < 80
    # One more above it, so the line read is the next row's.
    assert rows.nth(151).locator(".path-cell").first.inner_text() == was[0]
    assert rows.first.locator(".path-cell").first.inner_text().startswith("rose.gcode")


def test_a_retired_printers_prints_are_ticked_deleted_and_assigned(page):
    """The buttons count what is ticked, also of rows loaded by
    scrolling, and the prints given away are on the other printer's page."""
    page.answers.retire("V-Core")
    page.goto(page.url)
    page.locator("#retired-printers summary").click()
    _card(page, "V-Core").get_by_role("link", name="V-Core").click()
    rows = page.locator("#printer-prints tbody tr:not(.scroll-more-row)")
    assign = page.locator("#prints-ticked button").first
    delete = page.locator("#prints-ticked button").last
    untick = page.get_by_role("link", name="Deselect all")
    expect(assign).to_have_text("Assign all 230 prints to another printer…")
    expect(delete).to_have_text("Delete all 230 prints…")
    expect(untick).to_be_hidden()

    rows.nth(0).get_by_role("checkbox").check()
    expect(delete).to_have_text("Delete 1 print…")
    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    expect(rows).to_have_count(200)
    rows.nth(150).get_by_role("checkbox").check()
    expect(assign).to_have_text("Assign 2 prints to another printer…")
    untick.click()
    expect(assign).to_have_text("Assign all 230 prints to another printer…")
    rows.nth(0).get_by_role("checkbox").check()
    rows.nth(150).get_by_role("checkbox").check()

    # The bar stays in sight, so it is pressed from here.
    expect(delete).to_be_in_viewport()
    delete.click()
    popup = page.locator(".modal")
    expect(popup.locator(".modal-title")).to_have_text("Delete 2 prints of V-Core?")
    expect(popup.locator(".printer-models li")).to_have_count(2)
    expect(popup.locator(".printer-models li").first).to_contain_text("rose229.gcode")
    popup.get_by_role("link", name="Cancel").click()
    expect(popup).to_have_count(0)
    expect(delete).to_have_text("Delete 2 prints…")
    delete.click()
    popup.get_by_role("button", name="Delete 2 prints").click()
    expect(page.locator(".job-busy")).to_have_text("2 prints are deleted.")

    assign.click()
    expect(popup.locator(".modal-title")).to_have_text("Assign 228 prints of V-Core")
    expect(popup.locator(".printer-models li").last).to_have_text("and 168 more")
    press = popup.get_by_role("button", name="Assign 228 prints")
    press.click()  # no printer is chosen, so nothing is sent
    expect(popup).to_have_count(1)
    popup.locator("select").select_option(label="V-Minion")
    press.click()
    expect(page.locator(".job-busy")).to_have_text(
        "228 prints are assigned to V-Minion. V-Core has no prints left, so it can be deleted."
    )
    page.locator(".job-busy").get_by_role("link", name="V-Minion").click()
    expect(page.locator("h2")).to_have_text("Printers / V-Minion")
    expect(rows.first).to_contain_text("printed on V-Core")
    assert page.evaluate("document.documentElement.scrollWidth") <= 1280
