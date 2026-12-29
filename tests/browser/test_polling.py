"""Polled fragments in a browser: base.html redraws every element
webui/polling.polled marks, comparing each answer with the element's copy as
the server drew it, and text selected in what did not change stays selected."""

from __future__ import annotations

import threading

import pytest

from tests.browser.conftest import _serve, login
from tests.browser.test_activity import served  # noqa: F401 - the fixture
from tests.unit.test_import_wizard import MODELS
from tests.unit.test_import_wizard import config as wizard_config  # noqa: F401 - the fixture

from omnichest3d.webui.pipeline_jobs import ProgressSnapshot

sync_api = pytest.importorskip("playwright.sync_api")

# A marked element put on a real page, as polled writes one, asking `url`
# every second.
_PUT = """([html]) => {
  const holder = document.createElement('div');
  holder.id = 'holder';
  holder.innerHTML = html;
  document.querySelector('main').appendChild(holder);
  htmx.process(holder);
}"""

POLLING = (
    '<div id="probe" class="a" data-redraw="changed" hx-get="/probe" hx-trigger="every 1s"'
    ' hx-target="this" hx-swap="outerHTML"><p>one</p><p>two</p></div>'
)
ENDED = '<div id="probe" class="b" data-redraw="changed"><p>one</p><p>two</p></div>'


def _page(browser, base):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/tags")
    return page


def _select(page, selector: str) -> str:
    """The text of `selector` selected, as a person dragging over it would."""
    return page.evaluate(
        """(selector) => {
          const range = document.createRange();
          range.selectNodeContents(document.querySelector(selector));
          const selection = window.getSelection();
          selection.removeAllRanges();
          selection.addRange(range);
          return selection.toString();
        }""",
        selector,
    )


def test_a_poll_its_first_answer_ends_stops_asking(browser, live_server):
    """The first answer after the page was drawn was compared with the
    page's children and never with the element's own markup, so an
    answer without the polling attributes left them in place and the
    element asked every 3 seconds until the page was left - and kept its
    old class."""
    base, _, _ = live_server
    page = _page(browser, base)
    asked = []

    def answer(route):
        asked.append(1)
        route.fulfill(status=200, content_type="text/html", body=ENDED)

    page.route("**/probe", answer)
    page.evaluate(_PUT, [POLLING])
    page.wait_for_timeout(4500)

    assert len(asked) == 1
    assert page.get_attribute("#probe", "hx-trigger") is None
    assert page.get_attribute("#probe", "class") == "b"
    page.close()


def test_a_fragment_drawn_again_by_what_holds_it_shows_its_own_next_answer(browser, live_server):
    """The copy was the last answer of the element's own request, so once
    its holder drew it again, an answer that agreed with that older copy
    replaced nothing: shown x, drawn y by its holder, answered x - it went
    on showing y. The copy is taken again from every swap that draws the
    element (it polls, slowly, so that it keeps one)."""
    base, _, _ = live_server
    page = _page(browser, base)
    poll = 'hx-get="/probe-x" hx-trigger="every 60s" hx-target="this" hx-swap="outerHTML"'
    x = f'<div id="probe" data-redraw="changed" {poll}><p>x</p><p>same</p></div>'
    y = f'<div id="probe" data-redraw="changed" {poll}><p>y</p><p>same</p></div>'
    page.route("**/probe-x", lambda route: route.fulfill(status=200, content_type="text/html", body=x))
    page.route("**/holder-y", lambda route: route.fulfill(status=200, content_type="text/html", body=y))
    page.evaluate(_PUT, [x])

    shown = page.evaluate(
        """async () => {
          const pause = (ms) => new Promise((done) => setTimeout(done, ms));
          const shown = [];
          await htmx.ajax('GET', '/probe-x', { target: '#probe', swap: 'outerHTML' }); await pause(100);
          shown.push(document.querySelector('#probe p').textContent);
          await htmx.ajax('GET', '/holder-y', { target: '#holder', swap: 'innerHTML' }); await pause(100);
          shown.push(document.querySelector('#probe p').textContent);
          await htmx.ajax('GET', '/probe-x', { target: '#probe', swap: 'outerHTML' }); await pause(100);
          shown.push(document.querySelector('#probe p').textContent);
          return shown;
        }"""
    )

    assert shown == ["x", "y", "x"]
    page.close()


def test_a_class_that_changes_back_is_drawn_back(browser, live_server):
    """htmx keeps the old element's class on the new one until it settles,
    ~20 ms after the swap, so a copy taken from the page at the swap held
    the old class: a polling element drawn a, b, a went on showing b. The
    copy is taken from the answer."""
    base, _, _ = live_server
    page = _page(browser, base)
    poll = 'hx-get="/probe" hx-trigger="every 60s" hx-target="this" hx-swap="outerHTML"'
    answers = {name: f'<div id="probe" class="{name}" data-redraw="changed" {poll}><p>one</p></div>' for name in "ab"}
    page.route("**/as-a", lambda route: route.fulfill(status=200, content_type="text/html", body=answers["a"]))
    page.route("**/as-b", lambda route: route.fulfill(status=200, content_type="text/html", body=answers["b"]))
    page.evaluate(_PUT, [answers["a"]])

    shown = page.evaluate(
        """async () => {
          const pause = (ms) => new Promise((done) => setTimeout(done, ms));
          const shown = [];
          for (const url of ['/as-a', '/as-b', '/as-a']) {
            await htmx.ajax('GET', url, { target: '#probe', swap: 'outerHTML' }); await pause(150);
            shown.push(document.querySelector('#probe').className);
          }
          return shown;
        }"""
    )

    assert shown == ["a", "b", "a"]
    page.close()


def test_an_answer_that_is_a_whole_page_is_compared_by_the_elements_id(browser, live_server):
    """A step's own look comes back as its whole page after the redirect,
    and htmx takes the step out of it (hx-select). The comparison took the
    page's first element, so the step was swapped whole; it takes the one
    with the step's id, and what did not change keeps its selection."""
    base, _, _ = live_server
    page = _page(browser, base)
    whole = (
        "<!doctype html><html><head><title>A page</title></head><body><header><a href='/'>Home</a></header>"
        '<main><div id="probe" data-redraw="changed"><p>one</p><p>two, changed</p></div></main></body></html>'
    )
    page.route("**/whole", lambda route: route.fulfill(status=200, content_type="text/html", body=whole))
    page.evaluate(_PUT, ['<div id="probe" data-redraw="changed"><p>one</p><p>two</p></div>'])

    assert _select(page, "#probe p") == "one"
    page.evaluate("() => htmx.ajax('GET', '/whole', { target: '#probe', swap: 'outerHTML', select: '#probe' })")
    page.wait_for_function("() => document.querySelector('#probe').innerText.includes('two, changed')")

    assert page.evaluate("() => window.getSelection().toString()") == "one"
    assert page.locator("#probe").count() == 1
    page.close()


@pytest.fixture
def wizard_served(wizard_config):  # noqa: F811 - the fixture imported above
    base, stop = _serve(wizard_config)
    yield base
    stop()


def test_text_selected_in_the_wizard_stays_selected_when_it_is_drawn_again(browser, wizard_served):
    """The wizard's steps, polled every 3 seconds while a library is read,
    were swapped whole at each poll; they are marked now, as the Libraries
    tab is."""
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, wizard_served)
    page.goto(f"{wizard_served}/admin/libraries/add/{MODELS}")
    page.wait_for_selector("#import-wizard .wizard-steps li")
    steps = page.locator("#import-wizard .wizard-steps li").count()

    chosen = _select(page, "#import-wizard .wizard-steps li")
    assert chosen.strip()
    kept = page.evaluate(
        """async ([url, times]) => {
          for (let i = 0; i < times; i++) {
            await htmx.ajax('GET', url, { target: '#import-wizard', swap: 'outerHTML' });
            await new Promise((done) => setTimeout(done, 100));
          }
          return window.getSelection().toString();
        }""",
        [f"/admin/libraries/add/{MODELS}/status", 3],
    )

    assert kept == chosen
    assert page.locator("#import-wizard .wizard-steps li").count() == steps
    page.close()


def _scan_running(app, lines: int) -> threading.Event:
    """A print archive scan a quarter done, its log `lines` long,
    running until the returned event is set. No file is read."""
    finish = threading.Event()
    log = tuple(f"checked pack {n}" for n in range(lines))

    def target(cancel):
        app.state.print_archive_jobs.update_progress(ProgressSnapshot(log_lines=log, total=400, completed=100))
        while not cancel.is_set() and not finish.is_set():
            cancel.wait(0.1)
        return "Every pack matched."

    assert app.state.print_archive_jobs.start("print_archive_scan", target)
    for _ in range(100):
        progress = app.state.print_archive_jobs.current.progress
        if progress and progress.total:
            return finish
        threading.Event().wait(0.05)
    raise AssertionError("the job never said how far it was")


_REDRAW_PANEL = """async ([times]) => {
  // The panel drawn again `times` times from its own answer, as its 3-second poll does.
  for (let i = 0; i < times; i++) {
    await htmx.ajax('GET', '/admin/print-archive/scan/status',
      { target: '#print-archive-job-status', swap: 'outerHTML' });
    await new Promise((done) => setTimeout(done, 100));
  }
}"""


def test_text_selected_in_a_job_panel_stays_selected_while_its_count_moves(browser, served):  # noqa: F811
    """A job's panel was swapped whole every 3 seconds; it is marked now, and
    only what changed is replaced."""
    base, app = served
    finish = _scan_running(app, lines=3)
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/prints")
    page.wait_for_selector("#print-archive-job-status .pipeline-lines")
    assert "Items: 100/400" in page.inner_text("#print-archive-job-status")

    assert _select(page, "#print-archive-job-status .pipeline-state") == "Processing…"
    app.state.print_archive_jobs.update_progress(
        ProgressSnapshot(log_lines=("checked pack 0",), total=400, completed=200)
    )
    page.evaluate(_REDRAW_PANEL, [2])

    assert "Items: 200/400" in page.inner_text("#print-archive-job-status")
    assert page.get_attribute("#print-archive-job-status .items-bar-fill", "style") == "width: 50%"
    assert page.evaluate("() => window.getSelection().toString()") == "Processing…"
    finish.set()
    page.close()


_LOG_AT_ITS_END = """() => {
  const log = document.querySelector('#print-archive-job-status .pipeline-log');
  return log.scrollHeight > log.clientHeight && log.scrollTop + log.clientHeight >= log.scrollHeight - 2;
}"""


_LOG = "#print-archive-job-status .pipeline-log"

# The line at the top of the log's window, read where a person would see it.
_TOP_LINE = """() => {
  const log = document.querySelector('#print-archive-job-status .pipeline-log');
  log.scrollIntoView({ block: 'center' });
  const box = log.getBoundingClientRect();
  const range = document.caretRangeFromPoint(box.left + 12, box.top + parseFloat(getComputedStyle(log).paddingTop) + 3);
  const text = range.startContainer.data;
  const start = text.lastIndexOf('\\n', range.startOffset - 1) + 1;
  const end = text.indexOf('\\n', start);
  return text.slice(start, end < 0 ? undefined : end);
}"""


def _log_page(browser, base):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/prints")
    page.click("#print-archive-job-status .pipeline-items")  # its log opens
    page.wait_for_selector(_LOG)
    return page


def _lines(app, first: int, last: int) -> None:
    """The job's log, lines `first` to `last`, as the server keeps them."""
    log = tuple(f"checked pack {n}" for n in range(first, last + 1))
    app.state.print_archive_jobs.update_progress(ProgressSnapshot(log_lines=log, total=400, completed=101))


def test_a_job_log_at_its_end_follows_its_new_lines_and_one_scrolled_up_stays(browser, served):  # noqa: F811
    """The log jumped to its end at every new line, though scrolled up to
    read. It follows its end only while it is at its end."""
    base, app = served
    finish = _scan_running(app, lines=200)
    page = _log_page(browser, base)
    assert page.evaluate(_LOG_AT_ITS_END)

    _lines(app, 0, 200)
    page.evaluate(_REDRAW_PANEL, [1])
    assert "checked pack 200" in page.inner_text(_LOG)
    assert page.evaluate(_LOG_AT_ITS_END)

    page.evaluate("(log) => { document.querySelector(log).scrollTop = 0; }", _LOG)
    _lines(app, 0, 201)
    page.evaluate(_REDRAW_PANEL, [2])
    assert "checked pack 201" in page.inner_text(_LOG)
    assert page.evaluate("(log) => document.querySelector(log).scrollTop", _LOG) == 0
    finish.set()
    page.close()


def test_a_job_log_scrolled_up_keeps_its_lines_in_view_as_old_ones_leave_the_top(browser, served):  # noqa: F811
    """The server keeps the last 500 lines: past them, a line leaves the
    top for each that comes. The reader's lines stay where they were."""
    base, app = served
    finish = _scan_running(app, lines=200)
    page = _log_page(browser, base)
    page.evaluate("(log) => { const el = document.querySelector(log); el.scrollTop = el.scrollHeight / 2; }", _LOG)
    reading = page.evaluate(_TOP_LINE)
    assert reading.startswith("checked pack ")

    _lines(app, 3, 202)
    page.evaluate(_REDRAW_PANEL, [1])

    assert "checked pack 0" not in page.inner_text(_LOG) and "checked pack 202" in page.inner_text(_LOG)
    assert page.evaluate(_TOP_LINE) == reading
    assert not page.evaluate(_LOG_AT_ITS_END)
    finish.set()
    page.close()


def test_text_selected_in_a_job_log_stays_selected_as_lines_come_and_go(browser, served):  # noqa: F811
    """The log was replaced whole by every new line, and a selection in
    it was lost."""
    base, app = served
    finish = _scan_running(app, lines=200)
    page = _log_page(browser, base)
    chosen = page.evaluate(
        """(log) => {
          const node = document.querySelector(log).firstChild;
          const start = node.data.indexOf('checked pack 150');
          const range = document.createRange();
          range.setStart(node, start);
          range.setEnd(node, start + 'checked pack 150'.length);
          window.getSelection().removeAllRanges();
          window.getSelection().addRange(range);
          return window.getSelection().toString();
        }""",
        _LOG,
    )
    assert chosen == "checked pack 150"

    _lines(app, 0, 200)
    page.evaluate(_REDRAW_PANEL, [1])
    assert page.evaluate("() => window.getSelection().toString()") == chosen
    _lines(app, 2, 203)
    page.evaluate(_REDRAW_PANEL, [1])

    assert "checked pack 203" in page.inner_text(_LOG)
    assert page.evaluate("() => window.getSelection().toString()") == chosen
    finish.set()
    page.close()


def test_the_progress_control_drawn_idle_takes_a_running_jobs_interval_at_its_first_answer(
    browser, served  # noqa: F811
):
    """On a real element: the bar is drawn idle (every 30 seconds) and its
    first answer is a running job's (every 3). If the first answer never
    changed its own attributes, the bar would go on asking every 30 seconds,
    looking idle."""
    base, app = served
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/tags")
    assert "every 30s" in page.get_attribute("#activity", "hx-trigger")
    finish = _scan_running(app, lines=1)

    page.evaluate("() => htmx.trigger(document.body, 'activity-changed')")
    page.wait_for_function("() => document.querySelector('#activity').getAttribute('hx-trigger').includes('every 3s')")
    # htmx keeps the old class on the new element until it settles.
    page.wait_for_function("() => !document.querySelector('#activity').classList.contains('htmx-settling')")

    assert "is-idle" not in page.get_attribute("#activity", "class")
    assert page.locator("#activity .activity-gauge").count() == 1
    finish.set()
    page.close()


def test_the_bars_button_still_says_its_panel_is_open_after_a_redraw_draws_it_again(browser, served):  # noqa: F811
    """A second task starting while the panel is open draws the bar's
    button again, with the server's aria-expanded="false". A swap told it
    the panel was open again (htmx:afterSettle); a redraw settles nothing,
    so it announces itself (omnichest:redrawn) and the button is told then."""
    base, app = served
    first = _scan_running(app, lines=1)
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    login(page, base)
    page.goto(f"{base}/tags")
    page.click("button.activity-button")
    assert page.get_attribute("button.activity-button", "aria-expanded") == "true"
    copied = threading.Event()

    def copying(cancel):
        app.state.database_jobs.update_progress(ProgressSnapshot(log_lines=(), total=10, completed=1))
        while not cancel.is_set() and not copied.is_set():
            cancel.wait(0.1)
        return "done"

    assert app.state.database_jobs.start("database_copy", copying)
    page.evaluate(
        "async () => { await htmx.ajax('GET', '/activity', { target: '#activity', swap: 'outerHTML' }); }"
    )
    page.wait_for_function("() => document.querySelectorAll('#activity .activity-gauge').length === 2")

    assert page.get_attribute("button.activity-button", "aria-expanded") == "true"
    assert page.locator("#activity-panel").is_visible()
    copied.set()
    first.set()
    page.close()
