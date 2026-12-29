"""A library's own settings in a browser: the pop-up over its tab, which
follows a new name, Set aside, and the gray tab that brings the library
back."""

from tests.browser.conftest import login
from tests.browser.test_library_watching import served  # noqa: F401
from omnichest3d import library_db, library_folders
from omnichest3d.execution.reconcile import reconcile_library


def test_the_tab_follows_the_pop_up_and_a_library_is_set_aside_and_brought_back(browser, served, tmp_path):  # noqa: F811
    base, config, _ = served
    dragon = tmp_path / "Models" / "Fantasy" / "Dragon"
    dragon.mkdir(parents=True)
    (dragon / "dragon.stl").write_bytes(b"solid x\nendsolid x\n")
    conn = library_db.connect(config.database_path)
    library = library_folders.add(conn, config, str(tmp_path / "Models"), user_id=None)
    conn.close()
    reconcile_library(config)
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/admin/libraries?library={library.id}")
    page.get_by_role("link", name="Library settings…").click()
    name = page.get_by_label("Name:")
    name.fill("Curated")
    name.press("Tab")
    page.locator(".import-tab.is-selected", has_text="Curated").wait_for()
    # The pop-up stays over the tab drawn again.
    assert name.input_value() == "Curated"
    for scheme in ("light", "dark"):
        page.emulate_media(color_scheme=scheme)
        page.screenshot(path=str(tmp_path / f"settings-{scheme}.png"))
    page.get_by_role("button", name="About Set aside").hover()
    # Its text is not cut off at the pop-up's edge.
    assert page.locator(".library-settings-leave .help-text").evaluate(
        "text => { const r = text.getBoundingClientRect();"
        " return text.contains(document.elementFromPoint(r.left + 20, r.bottom - 5)); }"
    )
    page.screenshot(path=str(tmp_path / "settings-help.png"))

    page.get_by_role("button", name="Set aside", exact=True).click()
    gray = page.locator(".import-tab-aside.is-selected", has_text="Curated")
    gray.wait_for()
    assert page.locator(".modal").count() == 0
    assert page.locator(".import-tab").last.inner_text().startswith("Curated")
    for scheme in ("light", "dark"):
        page.emulate_media(color_scheme=scheme)
        page.screenshot(path=str(tmp_path / f"aside-{scheme}.png"))

    page.get_by_role("button", name="Use this path").click()
    page.get_by_role("link", name="Library settings…").wait_for()
    assert gray.count() == 0
    page.goto(f"{base}/admin/settings")
    page.locator("#settings-libraries").scroll_into_view_if_needed()
    page.screenshot(path=str(tmp_path / "default.png"))
    page.close()
