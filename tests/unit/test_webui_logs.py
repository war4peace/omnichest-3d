"""The Logs page (routes_admin_system.logs_page, admin/logs.html).

The logs, read from the WebUI and nicely formatted.
"""

import re

import pytest
from fastapi.testclient import TestClient

from omnichest3d.config import Config
from omnichest3d.webui.app import create_app

_APP_LINE = (
    "2026-09-09 15:02:14,334 INFO     omnichest3d.execution.thumbnailing: "
    "thumbnail backfill skipped 339 of 375 models\n"
)
_ACCESS_LINE = (
    '2026-09-09 15:02:16,624 INFO     uvicorn.access: 192.0.2.90:8635 - '
    '"GET /admin/thumbnails/backfill/status HTTP/1.1" 200\n'
)
_FAILURE = (
    "2026-08-28 06:33:38,381 ERROR    omnichest3d.webui.pipeline_jobs: pipeline job failed\n"
    "Traceback (most recent call last):\n"
    "MemoryError: Unable to allocate 17.8 GiB\n"
)


def _config(tmp_path, log_file):
    for d in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / d).mkdir(exist_ok=True)
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
        log_file=log_file,
    )


def _admin_client(config):
    client = TestClient(create_app(config))
    client.__enter__()
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/setup").text).group(1)
    client.post(
        "/setup",
        data={
            "display_name": "owner",
            "password": "testpass123",
            "confirm_password": "testpass123",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    return client


@pytest.fixture
def client(tmp_path):
    log_file = tmp_path / "server.log"
    log_file.write_text(_FAILURE + _ACCESS_LINE * 20 + _APP_LINE, encoding="utf-8")
    made = _admin_client(_config(tmp_path, log_file))
    yield made
    made.__exit__(None, None, None)


def test_the_page_is_reachable_from_the_admin_nav(client):
    assert '<a href="/admin/logs"' in client.get("/admin/import").text
    assert client.get("/admin/logs").status_code == 200


def test_only_an_admin_may_read_the_log(tmp_path):
    """A log is the one page that reliably holds paths, hostnames and
    whatever an exception was carrying."""
    log_file = tmp_path / "server.log"
    log_file.write_text(_APP_LINE, encoding="utf-8")
    with TestClient(create_app(_config(tmp_path, log_file))) as anonymous:
        response = anonymous.get("/admin/logs", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


def test_http_requests_are_hidden_by_default_and_shown_when_asked(client):
    """20 poll lines against 2 real ones here; in a real log it was
    1,735 against 172."""
    default = client.get("/admin/logs").text
    assert default.count('class="log-row"') == 2
    assert "uvicorn.access" not in default

    shown = client.get("/admin/logs?http=1").text
    assert shown.count('class="log-row"') == 22
    assert "uvicorn.access" in shown


def test_a_traceback_is_folded_behind_its_own_control(client):
    page = client.get("/admin/logs?level=ERROR").text

    assert page.count('class="log-row"') == 1
    assert "pipeline job failed" in page
    assert '<details class="log-trace">' in page
    assert "2 more lines" in page
    assert "MemoryError: Unable to allocate 17.8 GiB" in page


def test_the_level_and_the_search_narrow_the_page(client):
    assert client.get("/admin/logs?level=ERROR").text.count('class="log-row"') == 1
    assert client.get("/admin/logs?q=backfill").text.count('class="log-row"') == 1
    empty = client.get("/admin/logs?q=nothing+like+this")
    assert empty.text.count('class="log-row"') == 0
    assert "Nothing matched" in empty.text


def test_htmx_gets_the_rows_alone(client):
    """So a keystroke in the search box does not redraw the form under
    the caret."""
    partial = client.get("/admin/logs", headers={"hx-request": "true"}).text

    assert partial.lstrip().startswith('<div id="log-rows">')
    assert "<html" not in partial
    assert 'name="q"' not in partial


def test_a_server_logging_to_stderr_says_so_instead_of_looking_broken(tmp_path):
    """OMNICHEST_LOG_FILE is unset by default, which is right for the
    container this ships as - so an empty page here is a configuration
    fact, not a failure."""
    client = _admin_client(_config(tmp_path, None))
    try:
        page = client.get("/admin/logs").text
        assert "logging to stderr" in page
        assert "OMNICHEST_LOG_FILE" in page
        assert 'class="log-row"' not in page
    finally:
        client.__exit__(None, None, None)


def test_a_configured_log_file_that_is_not_there_does_not_claim_stderr(tmp_path):
    """The two empty states are different answers and must not share a
    message: this server IS configured to log to a file, so telling its
    operator they are logging to stderr sends them to fix a setting that
    is already right."""
    client = _admin_client(_config(tmp_path, tmp_path / "not-written-yet.log"))
    try:
        page = client.get("/admin/logs")
        assert page.status_code == 200
        assert "Nothing has been written to the log yet" in page.text
        assert "not-written-yet.log" in page.text
        assert "logging to stderr" not in page.text
    finally:
        client.__exit__(None, None, None)


def test_older_pages_back_through_the_file_carrying_the_filters(tmp_path):
    log_file = tmp_path / "server.log"
    log_file.write_text(
        "".join(
            f"2026-09-09 10:00:00,000 INFO     omnichest3d.a: line {n}\n" for n in range(450)
        ),
        encoding="utf-8",
    )
    client = _admin_client(_config(tmp_path, log_file))
    try:
        first = client.get("/admin/logs?q=line").text
        assert first.count('class="log-row"') == 200
        assert "line 449" in first and "line 250" in first
        assert "older=200" in first  # the Older link, carrying q=line
        assert "q=line" in first

        second = client.get("/admin/logs?q=line&older=200").text
        assert "line 249" in second and "line 50" in second
        assert "Entries 201–400" in second
        assert "older=0" in second  # and a way back
    finally:
        client.__exit__(None, None, None)
