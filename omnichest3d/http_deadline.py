"""One deadline for a whole HTTP request to an address an admin typed: a
printer's Moonraker (moonraker.py) and a household's Spoolman
(spoolman.py).

urllib's `timeout` is per socket operation: each read may wait that
long, so a server that sends a little within every wait holds the
request for as long as it likes. A deadline for the body alone, counted
once `open` has returned, is not enough: `open` returns only when the
status line and the headers are in, so headers sent a line a second
would hold a call for as long as they went on.

`HANDLERS` take the place of urllib's handlers for http:// and https://
in an opener, and every request through them is a `Request` made here,
which takes its deadline when it is made. Every read of its answer, the
status line and the headers as well as the body, waits no longer than
the socket's timeout or the time left, whichever is shorter, and none
starts once the deadline has passed. A read the deadline stops raises
`TooSlow`. Making the connection is bounded by the socket's timeout, as
before, and so is sending the request: neither waits on what a server
sends.

No thread is needed: http.client asks its socket for one file to read
the whole answer from (`HTTPResponse.__init__`), so the response class
here hands it one whose reads keep to the deadline.
"""

from __future__ import annotations

import functools
import http.client
import io
import time
import urllib.request
from typing import Any


class TooSlow(TimeoutError):
    """The answer had not all come by its request's deadline."""


class Request(urllib.request.Request):
    """A request whose answer must have come, whole, within `seconds` of
    its making."""

    def __init__(self, url: str, *, seconds: float, **kwargs: Any) -> None:
        super().__init__(url, **kwargs)
        self.deadline = time.monotonic() + seconds


class _Reads(io.RawIOBase):
    """A socket's reads, each held to the time left before the deadline."""

    def __init__(self, sock: Any, deadline: float) -> None:
        super().__init__()
        self._sock = sock
        # Through makefile, so the socket counts this reader among its
        # files and stays open while it is: urllib closes the
        # connection's socket as soon as the headers are in.
        self._raw = sock.makefile("rb", buffering=0)
        self._timeout = sock.gettimeout()
        self._deadline = deadline

    def readable(self) -> bool:
        return True

    def fileno(self) -> int:
        return self._raw.fileno()

    def readinto(self, buffer: Any) -> int | None:
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise TooSlow
        limited = self._timeout is None or left < self._timeout
        self._sock.settimeout(left if limited else self._timeout)
        try:
            return self._raw.readinto(buffer)
        except TimeoutError:
            if limited:
                raise TooSlow from None
            raise

    def close(self) -> None:
        if not self.closed:
            self._raw.close()
        super().close()


class _Socket:
    """All HTTPResponse asks of its socket: a file to read the answer
    from."""

    def __init__(self, sock: Any, deadline: float) -> None:
        self._sock = sock
        self._deadline = deadline

    def makefile(self, mode: str) -> io.BufferedReader:
        return io.BufferedReader(_Reads(self._sock, self._deadline))


class _Response(http.client.HTTPResponse):
    def __init__(self, sock: Any, *args: Any, deadline: float, **kwargs: Any) -> None:
        super().__init__(_Socket(sock, deadline), *args, **kwargs)


def _connection(connection_class: type[http.client.HTTPConnection], request: urllib.request.Request) -> Any:
    """What urllib makes a connection with: `connection_class`, its answer
    read by `request`'s deadline."""
    if not isinstance(request, Request):
        raise TypeError("a request through these handlers is an http_deadline.Request, which carries its deadline")

    def make(host: str, **kwargs: Any) -> http.client.HTTPConnection:
        connection = connection_class(host, **kwargs)
        connection.response_class = functools.partial(_Response, deadline=request.deadline)  # type: ignore[assignment]
        return connection

    return make


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(_connection(http.client.HTTPConnection, req), req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(_connection(http.client.HTTPSConnection, req), req, context=self._context)


#: For `urllib.request.build_opener`, in place of urllib's own handlers
#: for http:// and https://.
HANDLERS = (_HTTPHandler, _HTTPSHandler)
