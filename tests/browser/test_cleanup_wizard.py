"""Clean up this library in a browser: the wizard opens at the first step with
something to do; Skip this step moves on and the next step's look starts by
itself; an action's result stays in the step until Next, which opens the next
step, its look starting by itself too.
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import _serve, login
from tests.unit.test_junk import library  # noqa: F401 - one library's cases in small

sync_api = pytest.importorskip("playwright.sync_api")

STL_LIB = 1


@pytest.fixture
def served(library):  # noqa: F811 - the fixture imported above
    config, _conn, _folder, root = library
    base, stop = _serve(config)
    yield base, root
    stop()


def test_skip_then_a_step_s_look_its_action_and_next(browser, served):
    base, root = served
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/admin/libraries/{STL_LIB}/cleanup")

    # The archives come first: the wizard opens there, its look starting by
    # itself, and draws what it found - the test library's zip whose name lost
    # its extension, to open.
    opened = page.locator('.wizard-step[aria-current="step"]')
    assert "Archives" in opened.locator(".wizard-step-head").inner_text()
    page.wait_for_selector("#archives #archives-to-open", timeout=15000)
    page.locator("#archives .cleanup-bar button", has_text="Skip this step").click()

    # The extensions have something to do: the wizard opens there next.
    page.wait_for_url(f"{base}/admin/libraries/{STL_LIB}/cleanup?step=extensions")
    page.locator(".cleanup-bar button", has_text="Skip this step").click()

    # Junk opens, its look starting by itself, and draws what it found.
    page.wait_for_url(f"{base}/admin/libraries/{STL_LIB}/cleanup?step=junk")
    page.wait_for_selector("#junk .cleanup-action button.danger", timeout=15000)
    # Said as of the last successful check, a time ago.
    assert "Checked: " in page.locator("#wizard-step-1").inner_text()
    assert "Skipped. It found " in page.locator("#wizard-step-1").inner_text()
    # The Extensions step's list is the index's own, said in the
    # present.
    assert "Up to date: every file has been read for its extension. Skipped. " in page.locator(
        "#wizard-step-2"
    ).inner_text()
    assert page.locator("#junk .cleanup-bar").is_visible()
    assert not page.locator("#junk .cleanup-bar a", has_text="Next").count()

    page.locator("#junk .cleanup-action button.danger").click()
    # The step stays open, drawing what was done, and offers Next.
    page.wait_for_selector("#junk .cleanup-result", timeout=15000)
    assert page.url == f"{base}/admin/libraries/{STL_LIB}/cleanup?step=junk"
    assert "Removed 8 junk files" in page.inner_text("#junk .cleanup-result")
    assert not (root / "Fantasy/Knight/Thumbs.db").exists()
    page.locator("#junk .cleanup-bar a", has_text="Next").click()

    # The next step opens, and its look starts by itself.
    page.wait_for_url(f"{base}/admin/libraries/{STL_LIB}/cleanup?step=macos")
    page.wait_for_selector("#macos .cleanup-look time", timeout=15000)
    assert "Junk" in page.locator("#wizard-step-3").inner_text()
    page.close()
