"""How long a form may be: as long as a body may, and no shorter.

Starlette refuses a form of more than 1,000 fields, and a selection sends
a field for each pack or model ticked, so *Change category…* with 1,001
packs answered `{"detail":"Too many fields…"}` and nothing else. Its bound
is there for the memory a form can take, which is bounded before this:
no body is larger than 1 MB (webui/body_limit.py), 100,000 packs.

Every router of the WebUI takes `FormRoute` as its `route_class`, which is
where FastAPI lets the request it reads be another. An address holds a
selection too, where a button opens its confirmation: `LONGEST_ADDRESS`.
"""

from __future__ import annotations

import asyncio
import math
import socket
from collections.abc import Callable, Coroutine
from typing import Any

import uvicorn
from fastapi import Request, Response
from fastapi.routing import APIRoute
from starlette.types import ASGIApp

from omnichest3d.webui.body_limit import MAX_BODY

#: What the server reads of a request before its body, at most: uvicorn's
#: own 64 KB is the ids of some 6,500 packs, and a longer one was answered
#: *Invalid HTTP request received.*
LONGEST_ADDRESS = MAX_BODY


#: How long a stop waits for the requests in flight before it closes
#: them. uvicorn waits with no limit by default, and a stop must be done
#: inside a container's 60 seconds with the jobs' own wait after it. A
#: helper's long poll answers within a second of a stop
#: (webui/relay.py), so only a stuck request meets this.
REQUESTS_AT_A_STOP_SECONDS = 10


def server_config(app: ASGIApp, port: int, host: str = "0.0.0.0") -> uvicorn.Config:
    """The server `omnichest3d serve` runs (cli.py)."""
    return uvicorn.Config(
        app,
        host=host,
        port=port,
        log_config=None,
        h11_max_incomplete_event_size=LONGEST_ADDRESS,
        timeout_graceful_shutdown=REQUESTS_AT_A_STOP_SECONDS,
    )


class Server(uvicorn.Server):
    """uvicorn's server, with `at_stop` run at the end of its shutdown:
    after the requests in flight and the app's lifespan, before uvicorn
    raises the stop's signal again to end the process, which is why it
    cannot run after `run()` returns. In a thread, since it waits for
    jobs."""

    def __init__(self, config: uvicorn.Config, *, at_stop: Callable[[], None]):
        super().__init__(config)
        self._at_stop = at_stop

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        await super().shutdown(sockets=sockets)
        await asyncio.to_thread(self._at_stop)


class _Request(Request):
    def form(self, *, max_files: int | float = 1000, max_fields: int | float = math.inf, **bounds: Any):
        return super().form(max_files=max_files, max_fields=max_fields, **bounds)


class FormRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handle = super().get_route_handler()

        async def with_any_number_of_fields(request: Request) -> Response:
            return await handle(_Request(request.scope, request.receive, request._send))

        return with_any_number_of_fields
