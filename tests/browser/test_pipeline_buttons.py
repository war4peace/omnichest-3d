"""The Import page's buttons while a pipeline action runs.

Asked: during a run, Prepare and Run... are greyed, so the admin cannot start a
second job by accident. The unit tests pin the markup; this pins what a browser
does with it - nothing on a press while the run goes on, and the buttons back,
without a reload, once it ends: Prepare at once, and Run… once a Prepare has
finished.
"""

from __future__ import annotations

import threading

import pytest

from tests.browser.conftest import _precheck_config, _serve, login
from omnichest3d.webui.app import create_app

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


@pytest.fixture
def served(tmp_path):
    """A server whose library is ready for a pre-check and a run, so
    nothing but a running job holds the buttons back; and its app, to
    start that job in."""
    app = create_app(_precheck_config(tmp_path))
    base, stop = _serve(app.state.config, app)
    yield base, app
    stop()


def _run_until(app, action="run") -> threading.Event:
    """A job in the pipeline slot, a run unless said, going until the
    event is set."""
    finish = threading.Event()

    def target(cancel):
        while not cancel.is_set() and not finish.is_set():
            cancel.wait(0.1)
        return "<p>Run finished.</p>"

    assert app.state.pipeline_jobs.start(action, target)
    return finish


_GREYED = """() => {
    const actions = document.getElementById('pipeline-actions');
    const button = actions.querySelector('form[action$="/precheck"] button')
        || [...actions.querySelectorAll('.button')].find(b => b.textContent.startsWith('Run'));
    return {
        greyed: button.disabled || (button.getAttribute('aria-disabled') === 'true' && !button.hasAttribute('href')),
        colour: getComputedStyle(button).backgroundColor,
        title: button.title,
    };
}"""


def test_the_buttons_are_greyed_while_a_run_goes_and_come_back_when_it_ends(browser, served):
    """One on each tab: the page opens on the run's, and both say why
    they wait, in the same grey."""
    base, app = served
    finish = _run_until(app)
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/admin/import")
    assert page.url == f"{base}/admin/import"
    expect(page.locator(".pipeline-tab.is-selected")).to_have_text("Run")
    run = page.evaluate(_GREYED)
    # A press does nothing: no pop-up, no request.
    page.locator("#pipeline-actions .button", has_text="Run").click(force=True)
    page.wait_for_timeout(300)
    assert page.locator(".modal").count() == 0
    assert page.url == f"{base}/admin/import"

    page.click('.pipeline-tab:has-text("Prepare")')
    page.wait_for_url(f"{base}/admin/import/prepare")
    prepare = page.evaluate(_GREYED)

    assert (run["greyed"], prepare["greyed"]) == (True, True)
    assert run["colour"] == prepare["colour"]  # the same grey on both
    assert [run["title"], prepare["title"]] == ["Wait for the run to finish."] * 2

    finish.set()
    # The Prepare tab's next redraw says the run ended, draws its button
    # again, and says what to do with the downloads it left.
    page.locator("#pipeline-actions button:not([disabled])", has_text="Prepare").wait_for(timeout=10000)
    expect(page.locator("#job-status")).to_have_text("Press Prepare for the downloads left.")
    # And the Run tab shows the run. Run… waits for the next Prepare:
    # greyed, and a press opens nothing.
    page.click('.pipeline-tab:has-text("Run")')
    page.wait_for_url(f"{base}/admin/import/run")
    assert "Run finished." in page.inner_text("#job-status")
    run = page.evaluate(_GREYED)
    assert run["greyed"] and run["colour"] == prepare["colour"]
    assert run["title"].startswith("Press Prepare first. ")
    page.locator("#pipeline-actions .button", has_text="Run").click(force=True)
    page.wait_for_timeout(300)
    assert page.locator(".modal").count() == 0
    page.close()


def test_run_comes_back_on_its_tab_when_a_prepare_finishes(browser, served):
    """The Run tab, open while Prepare goes on, polls the slot: the redraw
    that says Prepare finished brings Run… back without a reload."""
    base, app = served
    finish = _run_until(app, "precheck")
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/admin/import/run")
    assert page.evaluate(_GREYED)["title"] == "Wait for Prepare to finish."

    finish.set()

    page.locator('#pipeline-actions a.button[href="/admin/import/run/confirm"]').wait_for(timeout=10000)
    page.click('#pipeline-actions a.button[href="/admin/import/run/confirm"]')
    page.locator(".modal .confirm-actions").wait_for(timeout=10000)
    page.close()
