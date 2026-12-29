"""One deadline for a whole request to an address an admin typed
(omnichest3d/http_deadline.py). What the deadline cuts short is in
test_spoolman.py and test_moonraker.py, against each reader; here, what
the handlers ask of every request."""

import socket
import urllib.request

import pytest

from omnichest3d import http_deadline


def test_a_request_without_a_deadline_is_refused_before_a_socket_is_opened():
    """So a read added later cannot go out with no deadline at all."""
    opener = urllib.request.build_opener(*http_deadline.HANDLERS)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        port = s.getsockname()[1]
        with pytest.raises(TypeError, match="carries its deadline"):
            opener.open(urllib.request.Request(f"http://127.0.0.1:{port}/"), timeout=1)
        s.setblocking(False)
        with pytest.raises(BlockingIOError):
            s.accept()  # nothing came


def test_an_answer_within_the_deadline_is_read_whole_however_it_comes(trickled_headers):
    """Each read waits no longer than the time left, and no read is cut
    short while time is left."""
    opener = urllib.request.build_opener(*http_deadline.HANDLERS)
    url = trickled_headers(lines=5, gap=0.01, body=b'{"ok": true}')

    with opener.open(http_deadline.Request(url, seconds=30.0), timeout=3.0) as response:
        assert response.status == 200
        assert response.headers["X-Line-4"] == "4"
        assert response.read() == b'{"ok": true}'
