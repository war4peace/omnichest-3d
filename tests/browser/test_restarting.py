"""The page a Restart answers with, in a real browser: it waits for the
server however long the new start takes, and goes on to the Import page
only when the new start answers, never the old one.

The test plays the exec, which `restart.schedule_restart` would do. The
first server goes on answering for a few seconds after the press, as an
old image does while the import finishes the item in hand; then a
second one comes up on the same port with its lifespan held ten
seconds, as a restored copy's first open holds it, before the port is
bound. The page a fixed refresh brought back went to the first server's
Import page four seconds on, or to the browser's own error page had
the first one gone.
"""

from __future__ import annotations

import asyncio
import threading
import time

import uvicorn

from tests.browser.conftest import _config, _free_port, login
from omnichest3d.webui import restart
from omnichest3d.webui.app import create_app

#: How long the first server goes on answering after the press.
OLD_ANSWERS = 5.0
#: How long the second one's lifespan is held before its port is bound.
HELD = 10.0


def _recorded(app, paths: list[str]):
    """`app`, with the path of every request it is asked written down."""

    async def asgi(scope, receive, send):
        if scope["type"] == "http":
            paths.append(scope["path"])
        await app(scope, receive, send)

    return asgi


def _held(app, seconds: float):
    """`app`, whose startup begins `seconds` late. uvicorn binds the
    port only once the lifespan has started, as on the real server."""

    async def asgi(scope, receive, send):
        if scope["type"] == "lifespan":
            await asyncio.sleep(seconds)
        await app(scope, receive, send)

    return asgi


def _server(app, port: int) -> uvicorn.Server:
    return uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))


def test_the_restarting_page_waits_for_the_new_start_however_long_it_takes(browser, tmp_path, monkeypatch):
    config = _config(tmp_path)
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    old_paths: list[str] = []
    new_paths: list[str] = []
    old = _server(_recorded(create_app(config), old_paths), port)
    old_thread = threading.Thread(target=old.run, daemon=True)
    old_thread.start()
    deadline = time.time() + 15
    while not old.started and time.time() < deadline:
        time.sleep(0.05)
    assert old.started
    new: dict[str, object] = {}

    def exec_later(**_steps):
        def run():
            time.sleep(OLD_ANSWERS)
            old.should_exit = True
            old_thread.join(10)
            server = _server(_held(_recorded(create_app(config), new_paths), HELD), port)
            new["server"] = server
            server.run()

        new["thread"] = threading.Thread(target=run, daemon=True)
        new["thread"].start()

    monkeypatch.setattr(restart, "schedule_restart", exec_later)
    page = browser.new_page()
    try:
        login(page, base)
        page.goto(f"{base}/admin/restart/confirm")
        with page.expect_navigation():
            page.click("button:has-text('Restart the server')")
        pressed = time.monotonic()
        since = len(old_paths)

        # The first server has gone and the second is not yet answering.
        page.wait_for_timeout((OLD_ANSWERS + HELD / 2) * 1000)
        assert page.url == f"{base}/admin/restart"
        assert page.get_by_role("heading", name="Restarting…").is_visible()
        # The page asked the first server, which answered, and stayed.
        assert "/login" in old_paths[since:]

        page.wait_for_url(f"{base}/admin/import", timeout=(HELD + 20) * 1000)

        assert time.monotonic() - pressed >= OLD_ANSWERS + HELD
        assert "/admin/import" not in old_paths[since:]
        assert "/admin/import" in new_paths
        assert page.get_by_role("heading", name="Restarting…").count() == 0
    finally:
        page.close()
        server = new.get("server")
        if server is not None:
            server.should_exit = True
            new["thread"].join(10)
        old.should_exit = True
        old_thread.join(5)
