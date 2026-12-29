"""Tags are typed one Enter after another, and a comma adds several.

Asked: "pressing Enter to save the tag should focus the cursor on the
Tags free text field ... (e.g. Alvaran, Enter, Genie, Enter, Statue,
Enter)". What only a browser can show: the box keeps the cursor across
each save, and a typist who does not wait for the page loses no letter
and no tag. The first version kept the cursor by giving the box a stable
id that htmx re-focuses after a swap - and at 30 ms a key it lost the
first letter of every tag after the first ("enie", "tatue"), which is
what the handler in base.html is for.
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import login

sync_api = pytest.importorskip("playwright.sync_api")

#: A quick typist's pace, and no pause after Enter.
_KEY_DELAY_MS = 30


def _chips(page, scope: str) -> list[str]:
    return page.evaluate(
        """(scope) => [...document.querySelectorAll(scope + ' .tag-chip:not(.tag-chip-ghost)')]
                .map(c => (c.querySelector('a') || c).childNodes[0].textContent.trim())""",
        scope,
    )


def _type_without_waiting(page, *tags: str) -> None:
    for tag in tags:
        page.keyboard.type(tag, delay=_KEY_DELAY_MS)
        page.keyboard.press("Enter")


def _count_tag_posts(page) -> list[str]:
    """Every tag POST the page sends, as it sends it - so a test can say
    that one Enter was one post: Enter raises `change` and `submit`
    both, and only one of them may send."""
    posts: list[str] = []
    page.on("request", lambda r: posts.append(r.url) if r.method == "POST" and "/tags" in r.url else None)
    return posts


def _wait_for_chips(page, scope: str, n: int) -> None:
    page.wait_for_function(
        "([scope, n]) => document.querySelectorAll(scope + ' .tag-chip').length === n",
        arg=[scope, n],
        timeout=15000,
    )


def test_the_precheck_tag_box_takes_tag_after_tag_at_typing_speed(browser, precheck_live_server):
    page = browser.new_page(viewport={"width": 1920, "height": 1000})
    login(page, precheck_live_server)
    page.goto(f"{precheck_live_server}/admin/import")
    page.click('button:has-text("Prepare")')
    page.wait_for_selector(".tags-cell input[type=text]", timeout=60000)
    cell_id = page.locator(".tags-cell").first.get_attribute("id")
    unit_id = cell_id.removeprefix("tags-cell-")
    scope = f"#{cell_id}"
    posts = _count_tag_posts(page)
    page.locator(f"{scope} input[type=text]").click()

    _type_without_waiting(page, "Alvaran", "Genie", "Statue, Disney")
    _wait_for_chips(page, scope, 4)

    assert _chips(page, scope) == ["Alvaran", "Genie", "Statue", "Disney"]
    assert page.evaluate("document.activeElement.id") == f"tag-input-{unit_id}"
    assert page.locator(f"{scope} input[type=text]").input_value() == ""
    assert len(posts) == 3, posts  # three Enters, three posts - not six
    page.close()


def test_leaving_the_precheck_tag_box_saves_the_tag_and_lets_the_focus_go(browser, precheck_live_server):
    """Asked: clicking outside the box saves what was typed, and the box
    does not take the focus back."""
    page = browser.new_page(viewport={"width": 1920, "height": 1000})
    login(page, precheck_live_server)
    page.goto(f"{precheck_live_server}/admin/import")
    page.click('button:has-text("Prepare")')
    page.wait_for_selector(".tags-cell input[type=text]", timeout=60000)
    scope = "#" + page.locator(".tags-cell").first.get_attribute("id")
    posts = _count_tag_posts(page)
    page.locator(f"{scope} input[type=text]").click()

    page.keyboard.type("Alvaran", delay=_KEY_DELAY_MS)
    page.locator("h4").first.click()
    _wait_for_chips(page, scope, 1)

    assert _chips(page, scope) == ["Alvaran"]
    assert not page.evaluate("(document.activeElement.id || '').startsWith('tag-input-')")
    assert len(posts) == 1
    page.close()


def test_a_pack_set_s_tag_box_takes_tag_after_tag_at_typing_speed(browser, precheck_set_live_server):
    """The set's row goes through the same queue, and what it adds lands on
    both archives - which its chips are the union of."""
    page = browser.new_page(viewport={"width": 1920, "height": 1000})
    login(page, precheck_set_live_server)
    page.goto(f"{precheck_set_live_server}/admin/import")
    page.click('button:has-text("Prepare")')
    page.wait_for_selector("#pack-sets .tags-cell input[type=text]", timeout=60000)
    cell_id = page.locator("#pack-sets .tags-cell").first.get_attribute("id")
    scope = f"#{cell_id}"
    posts = _count_tag_posts(page)
    page.locator(f"{scope} input[type=text]").click()

    _type_without_waiting(page, "Tolkien", "Tower, Dragon")
    _wait_for_chips(page, scope, 3)

    assert _chips(page, scope) == ["Tolkien", "Tower", "Dragon"]
    assert page.evaluate("document.activeElement.id").startswith("pack-set-tag-input-")
    assert len(posts) == 2, posts
    # Neither archive's own row offers a box of its own any more.
    assert page.locator(".report-table-planned .tags-cell input[type=text]").count() == 0
    # A chip's cross takes the tag off the pack - off both archives.
    page.locator(scope + " .tag-chip", has_text="Tower").locator(".tag-drop").click()
    _wait_for_chips(page, scope, 2)
    assert _chips(page, scope) == ["Tolkien", "Dragon"]
    page.close()


def test_the_pack_page_tag_box_takes_tag_after_tag_at_typing_speed(browser, live_server):
    base, pack_id, _model_id = live_server
    page = browser.new_page(viewport={"width": 1920, "height": 1000})
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")
    page.locator("#pack-tag-input").click()

    _type_without_waiting(page, "Alvaran", "Genie, Statue", "Disney")
    _wait_for_chips(page, "#pack-tags", 4)

    assert sorted(_chips(page, "#pack-tags")) == ["Alvaran", "Disney", "Genie", "Statue"]
    assert page.evaluate("document.activeElement.id") == "pack-tag-input"
    # The chips' own controls go through the same queue and still work.
    page.locator("#pack-tags .tag-chip", has_text="Disney").locator(".tag-drop-admin").click()
    _wait_for_chips(page, "#pack-tags", 3)
    assert "Disney" not in _chips(page, "#pack-tags")
    page.close()


def test_the_add_button_after_typing_adds_the_tag_once(browser, live_server):
    """The click on Add first takes the focus from the box - which saves
    it - and then submits a box that is already empty. One tag, one post."""
    base, pack_id, _model_id = live_server
    page = browser.new_page(viewport={"width": 1920, "height": 1000})
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}")
    posts = _count_tag_posts(page)
    page.locator("#pack-tag-input").click()

    page.keyboard.type("Alvaran", delay=_KEY_DELAY_MS)
    page.locator("#pack-tags .tag-add button").click()
    _wait_for_chips(page, "#pack-tags", 1)
    page.wait_for_timeout(500)

    assert _chips(page, "#pack-tags") == ["Alvaran"]
    assert len(posts) == 1, posts
    page.close()
