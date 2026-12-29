"""Admin -> Settings' boxes in a browser: the box of several lines looks like
the others, and the two color tolerances on one line save apart, a number up
to 100 has a box of four characters, and the naming rules are folded while
packs are not renamed."""

from tests.browser.conftest import login
from tests.browser.test_library_watching import served  # noqa: F401

_LOOK = """box => {
    const s = getComputedStyle(box);
    return [s.fontFamily, s.fontSize, s.color, s.backgroundColor, s.border, s.borderRadius, s.padding];
}"""


def test_the_boxes_look_alike_and_the_tolerances_save_apart(browser, served):  # noqa: F811
    base, _config, _ = served
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/admin/settings")
    same, close = page.get_by_label("Same", exact=True), page.get_by_label("Close", exact=True)
    for scheme in ("light", "dark"):
        page.emulate_media(color_scheme=scheme)
        assert page.get_by_label("Interchangeable materials:").evaluate(_LOOK) == same.evaluate(_LOOK)
    first, second = same.bounding_box(), close.bounding_box()
    assert first["y"] == second["y"] and first["x"] < second["x"]

    same.fill("3")
    with page.expect_response("**/admin/settings/colour-same"):
        close.click()
        close.fill("12")
    page.wait_for_function("!document.querySelector('.htmx-request, .htmx-swapping, .htmx-settling')")
    assert (same.input_value(), close.input_value()) == ("3", "12")
    with page.expect_response("**/admin/settings/colour-close"):
        close.press("Enter")
    page.reload()
    assert (same.input_value(), close.input_value()) == ("3", "12")
    page.close()


_FITS = """box => {
    const s = getComputedStyle(box);
    const room = box.clientWidth - parseFloat(s.paddingLeft) - parseFloat(s.paddingRight);
    const pen = document.createElement("canvas").getContext("2d");
    pen.font = s.font;
    return [room, pen.measureText("0").width];
}"""


def test_a_number_up_to_100_has_a_box_of_four_characters(browser, served):  # noqa: F811
    base, _config, _ = served
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/admin/settings")
    for slug in ("render-memory", "download-wait", "packs-at-once", "colour-same", "colour-close"):
        box = page.locator(f"#setting-{slug}-value")
        room, digit = box.evaluate(_FITS)
        assert abs(room - 4 * digit) <= 1.5, (slug, room, digit)
        box.evaluate("box => { box.value = '99.5'; }")
        assert box.evaluate("box => box.scrollWidth <= box.clientWidth"), slug
    page.goto(f"{base}/admin/database")
    room, digit = page.locator("#setting-database-copies-value").evaluate(_FITS)
    assert abs(room - 4 * digit) <= 1.5
    room, digit = page.locator("#setting-daily-backup-hour-value").evaluate(_FITS)
    assert room >= 5 * digit
    page.close()


def test_the_naming_rules_unfold_with_their_setting(browser, served):  # noqa: F811
    base, _config, _ = served
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/admin/settings")
    rename = page.get_by_label("Rename the packs of a library when it is added", exact=True)
    rules = page.locator("#setting-new-library-rules .naming-rule input")
    heading = page.locator("#setting-new-library-rules > summary")
    assert not rename.is_checked() and heading.is_visible() and not rules.first.is_visible()

    heading.click()  # can be read all the same, and not changed
    assert rules.first.is_visible() and rules.first.is_disabled()
    heading.click()
    assert not rules.first.is_visible()

    rename.check()
    rules.first.wait_for(state="visible")
    assert rules.first.is_enabled()
    was = rules.first.is_checked()
    with page.expect_response("**/admin/settings/new-library-rules"):
        rules.first.click()
    page.wait_for_function("!document.querySelector('.htmx-request, .htmx-swapping, .htmx-settling')")
    assert rules.first.is_visible() and rules.first.is_checked() is not was

    rename.uncheck()
    rules.first.wait_for(state="hidden")
    page.close()
