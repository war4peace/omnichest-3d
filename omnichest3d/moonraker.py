"""Reading a printer's Moonraker - and only reading it.

architecture.md, "Reading a printer" - decided: OmniChest 3D is not a printer
control panel. The choices here were measured against two printers, on Moonraker
API 1.4.0 and 1.2.1. The older of the two is the compatibility target.

THE PATH ALLOW-LIST IS THE POINT OF THIS MODULE. `GET /printer/emergency_stop` is
not method-guarded: it answers 200 and shuts the printer down, and it leaves no
line in Moonraker's request log - only the consequence. So "only ever GET" is not a
sufficient rule on this API, and this module does not rely on callers to remember a
better one: `READ_ONLY_PATHS` names every path it will request, and anything else
is refused before a socket is opened. A new read is added by adding its path here,
where the next person will see this paragraph.

AND IT IS NEVER STEPPED AROUND BY A REDIRECT. urllib's default opener follows a
301/302/303/307 for a GET and copies the request's headers - `X-Api-Key` included -
to wherever the `Location` points, another host as readily as the same one. So
whatever answers at an admin-entered address (a mistyped host, a reverse proxy, a
captive portal) could have had the server GET any path on the printer,
emergency_stop included, and hand over the key. `_OPENER` refuses every redirect,
the rule the Windows helper already follows, and ignores the environment's proxy
settings for the same reason. What comes back is read through a size cap and a
deadline that holds the headers as well as the body (omnichest3d/http_deadline.py),
so an address that streams without end cannot hold a server thread either.

Stdlib only (`urllib.request`). The feature is a few GETs returning JSON,
and the project declares every dependency with a reason; there is no
reason here.

TWO FAILURES, KEPT APART. `MoonrakerUnreachable` - refused, no route, DNS,
timeout - is a NORMAL outcome: a printer is off far more often than it is
on. It is a subclass of `MoonrakerError` (answered, but wrongly: an HTTP
error status, a body that is not JSON), so a caller that only needs "did it
work" can catch one thing. Neither message ever carries a response body. Moonraker
serves stored credentials in clear text from at least one endpoint
(`/server/webcams/list`), and `server.log` is tailed into a WebUI page, so
an error message that echoed what came back would be a way for a secret to
travel.
"""

from __future__ import annotations

import http.client
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from omnichest3d import http_deadline

logger = logging.getLogger(__name__)

#: Every path this module will request. See the module docstring before
#: adding one. `/printer/objects/query` is Klipper's status read, for the
#: Printers page; it answers only what it is asked and changes nothing.
#: `/server/files/metadata` is the slicer's header of one file, already
#: parsed by Moonraker - its estimated time and filament - for a print's
#: ETA. A read in Moonraker's own documentation; the write beside it,
#: `/server/files/metascan`, is a POST and is not here.
READ_ONLY_PATHS = frozenset(
    {"/server/info", "/server/history/list", "/printer/objects/query", "/server/files/metadata"}
)

#: Asked first, so an unreachable printer costs this and no more. TCP gave
#: up in 3.1 s on a host that did not exist.
SERVER_INFO_TIMEOUT = 3.0

#: urllib's timeout is per socket operation, not for the whole request, and
#: Moonraker serialises the entire history before sending a byte of it - so
#: this is the wait for that first byte. 665 jobs took 1.31 s on the Pi Zero.
HISTORY_TIMEOUT = 60.0

#: The most a response may hold. /server/info and a status poll are a few
#: hundred bytes; the history is ~0.5 KB a job, so 64 MB is over 100,000
#: jobs where a busy printer has hundreds.
SMALL_RESPONSE_BYTES = 1024 * 1024
HISTORY_RESPONSE_BYTES = 64 * 1024 * 1024

#: How long a whole request may take, from its making to the last byte of
#: its answer. The timeouts above are per socket operation, so without
#: this headers sent a line at a time, or a body a byte at a time, would
#: hold the thread for as long as they went on. The whole 665-job history
#: arrives in 1.3 s from a Pi Zero, so both limits sit far above anything
#: a printer does.
SMALL_READ_DEADLINE = 10.0
HISTORY_READ_DEADLINE = 120.0


#: What one status poll asks Klipper for - fields named, so the answer is a
#: few hundred bytes rather than every attribute of every object. Verified
#: against both real printers (API 1.2.1 and 1.4.0).
STATUS_FIELDS = {
    "print_stats": "state,filename,print_duration,filament_used,info",
    "virtual_sdcard": "progress",
    "extruder": "temperature,target",
    "heater_bed": "temperature,target",
    "display_status": "message,progress",
}


class MoonrakerError(Exception):
    """The printer answered, but not with what was asked for."""


class MoonrakerUnreachable(MoonrakerError):
    """Nothing answered at that address. Usually: the printer is off."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Turns every redirect into the HTTPError it would otherwise have
    followed, so get_json can refuse it by status."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


#: The one opener this module sends anything through: no redirects, no
#: proxy from the environment (an `http_proxy` would otherwise receive
#: the key along with the request), and each request held to its
#: deadline.
_OPENER = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}), *http_deadline.HANDLERS)


def normalize_url(raw: str) -> str:
    """The base address to store for a printer, or ValueError.

    A missing scheme becomes `http://`, because that is what a person
    types when they copy the address out of Mainsail's tab, and plain HTTP
    is what Moonraker speaks on a LAN. No port is added: Mainsail's proxy
    serves the same API on port 80 - both real printers answer at their
    bare hostname - so the address a person opens Mainsail at is already a
    working answer, and so is the same host on 7125.
    """
    text = raw.strip()
    if "://" not in text:
        text = f"http://{text}"
    parts = urllib.parse.urlsplit(text)
    if parts.scheme not in ("http", "https"):
        raise ValueError(f"a Moonraker address must be http:// or https://, not {parts.scheme}://")
    if not parts.hostname:
        raise ValueError(f"{raw!r} has no host in it")
    if parts.query or parts.fragment:
        raise ValueError(f"{raw!r} should be just the address, without ?… or #…")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))


def get_json(
    base_url: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    api_key: str | None = None,
    timeout: float,
    max_bytes: int = SMALL_RESPONSE_BYTES,
    read_deadline: float = SMALL_READ_DEADLINE,
) -> Any:
    """GET one allow-listed path and return its `result`."""
    if path not in READ_ONLY_PATHS:
        raise ValueError(f"{path} is not a path this module reads (see READ_ONLY_PATHS)")
    url = f"{base_url.rstrip('/')}{path}"
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    request = http_deadline.Request(url, method="GET", seconds=read_deadline)
    if api_key and api_key.strip():  # blank: one a copy left out
        request.add_header("X-Api-Key", api_key)
    logger.debug("GET %s%s", base_url, path)
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            body = _read_capped(response, path, max_bytes)
    # HTTPError first: it is a URLError, and a URLError is an OSError,
    # so the order of these three is the whole of their meaning.
    except urllib.error.HTTPError as e:
        e.close()
        if 300 <= e.code < 400:
            # No Location in the message either: it is part of what came
            # back, and the rule above is that nothing that came back is
            # repeated.
            raise MoonrakerError(f"{path} answered with a redirect, which this module never follows") from None
        raise MoonrakerError(f"{path} answered HTTP {e.code}") from None
    except urllib.error.URLError as e:
        raise MoonrakerUnreachable(f"{base_url} did not answer ({e.reason})") from None
    except http_deadline.TooSlow:
        raise MoonrakerUnreachable(f"{path} took longer than {read_deadline:g} s to answer") from None
    except (OSError, http.client.HTTPException) as e:
        raise MoonrakerUnreachable(f"{base_url} stopped answering ({type(e).__name__})") from None
    try:
        payload = json.loads(body)
    # RecursionError: JSON nested deeper than the parser goes.
    except (ValueError, RecursionError):
        raise MoonrakerError(f"{path} did not return JSON") from None
    if not isinstance(payload, dict) or "result" not in payload:
        raise MoonrakerError(f"{path} returned no result")
    return payload["result"]


def _read_capped(response: Any, path: str, max_bytes: int) -> bytes:
    """The body, or MoonrakerError if it is larger than `max_bytes`.

    `read1` rather than `read`: it returns whatever one socket read
    brings, so the cap is checked between reads instead of after a
    `read(n)` that would wait for all n bytes. The request's deadline
    holds each read.
    """
    chunks: list[bytes] = []
    received = 0
    while True:
        chunk = response.read1(64 * 1024)
        if not chunk:
            return b"".join(chunks)
        received += len(chunk)
        if received > max_bytes:
            raise MoonrakerError(f"{path} returned more than {max_bytes:,} bytes")
        chunks.append(chunk)


def fetch_server_info(base_url: str, *, api_key: str | None = None) -> dict[str, Any]:
    """`klippy_state`, `components`, `api_version`. Read before anything
    else: it is the cheapest request, so an unreachable printer is found
    out here; and `components` is how a capability is detected - RatOS
    ships its own selection, and a version string is the wrong thing to
    branch on."""
    result = get_json(base_url, "/server/info", api_key=api_key, timeout=SERVER_INFO_TIMEOUT)
    if not isinstance(result, dict):
        raise MoonrakerError("/server/info returned something other than an object")
    return result


def fetch_history(base_url: str, *, api_key: str | None = None) -> list[dict[str, Any]]:
    """Every job in the printer's history, oldest first.

    `limit=0` because the default is 50 while `count` reports the full
    match - an importer that trusted `count` would take the newest 50,
    report all of them, and look as if it had worked. That trap is why
    this does not trust `limit=0` either: it checks the count, and keeps
    asking from the offset it has reached until it has them all.

    Never `before`: it answers HTTP 500 whenever the history holds a job
    with no `end_time`, on both real printers. Never `since` either - it
    is exclusive, so it cannot re-fetch the print that was still running
    at the last import, which is the one that most needs it. The whole
    history is 0.9 s from a Pi 4 and 1.3 s from a Pi Zero.
    """
    jobs: list[dict[str, Any]] = []
    offset = 0
    while True:
        result = get_json(
            base_url,
            "/server/history/list",
            params={"limit": 0, "order": "asc", "start": offset},
            api_key=api_key,
            timeout=HISTORY_TIMEOUT,
            max_bytes=HISTORY_RESPONSE_BYTES,
            read_deadline=HISTORY_READ_DEADLINE,
        )
        page = result.get("jobs") if isinstance(result, dict) else None
        if not isinstance(page, list):
            raise MoonrakerError("/server/history/list returned no job list")
        # The offset counts what the printer SENT, not what was kept, or a
        # page holding anything that is not a job would shift every later
        # page back over jobs already read.
        offset += len(page)
        jobs.extend(job for job in page if isinstance(job, dict))
        count = result.get("count")
        if not page or not isinstance(count, int) or offset >= count:
            return jobs


@dataclass(frozen=True)
class PrinterStatus:
    """What one poll saw. Everything but `klippy_state` is None unless
    Klipper was `ready`, because until then `print_stats` is not worth
    reading - see fetch_status."""

    klippy_state: str
    state: str | None = None
    filename: str | None = None
    progress: float | None = None
    #: The slicer's own progress, from its M73 lines, where the file
    #: has them: display_status.progress. Otherwise Klipper reports the
    #: file's progress here as well.
    display_progress: float | None = None
    print_seconds: float | None = None
    #: Filament pushed so far, in mm: print_stats.filament_used.
    filament_used: float | None = None
    current_layer: int | None = None
    total_layer: int | None = None
    extruder: tuple[float | None, float | None] | None = None
    bed: tuple[float | None, float | None] | None = None
    message: str | None = None


def fetch_status(base_url: str, *, api_key: str | None = None) -> PrinterStatus:
    """What the printer is doing right now: two requests, in that order.

    `/server/info` first, because Moonraker outlives Klipper and says so
    there. The second request is only made when Klipper is `ready`: with
    Klipper in `shutdown`, `printer/objects/query` still answers 200 and
    reports `print_stats.state` as `standby` with no file -
    indistinguish-able from a healthy idle printer. It is the one lie this
    module has to know to refuse.
    """
    info = fetch_server_info(base_url, api_key=api_key)
    if not info.get("klippy_connected", True):
        return PrinterStatus(klippy_state="disconnected")
    klippy_state = str(info.get("klippy_state") or "unknown")
    if klippy_state != "ready":
        return PrinterStatus(klippy_state=klippy_state)

    result = get_json(
        base_url, "/printer/objects/query", params=STATUS_FIELDS, api_key=api_key, timeout=SERVER_INFO_TIMEOUT
    )
    objects = result.get("status") if isinstance(result, dict) else None
    if not isinstance(objects, dict):
        raise MoonrakerError("/printer/objects/query returned no status")
    # An object the printer does not have (no heated bed, no display) is
    # simply absent from the answer, so every read tolerates a missing one.
    stats = _object(objects, "print_stats")
    info_block = stats.get("info") if isinstance(stats.get("info"), dict) else {}
    return PrinterStatus(
        klippy_state=klippy_state,
        state=_text(stats.get("state")),
        filename=_text(stats.get("filename")),
        progress=_float(_object(objects, "virtual_sdcard").get("progress")),
        display_progress=_float(_object(objects, "display_status").get("progress")),
        print_seconds=_float(stats.get("print_duration")),
        filament_used=_float(stats.get("filament_used")),
        current_layer=_int(info_block.get("current_layer")),
        total_layer=_int(info_block.get("total_layer")),
        extruder=_heater(objects, "extruder"),
        bed=_heater(objects, "heater_bed"),
        message=_text(_object(objects, "display_status").get("message")),
    )


@dataclass(frozen=True)
class FileEstimate:
    """What the slicer said of one file: its estimated print time in seconds and
    its filament in mm, either None where the header has none. Both were in every
    file both printers had printed, and the filament matched what was used to a
    median of 1.002."""

    estimated_time: float | None = None
    filament_total: float | None = None


def fetch_file_estimate(base_url: str, filename: str, *, api_key: str | None = None) -> FileEstimate:
    """The slicer's estimates for `filename`, a path under the printer's
    gcodes folder as print_stats names it, from the header Moonraker
    parsed when the file arrived. One small read (1.2 KB for a real
    file), asked once a print (webui/printer_glance.py keeps it)."""
    result = get_json(
        base_url,
        "/server/files/metadata",
        params={"filename": filename},
        api_key=api_key,
        timeout=SERVER_INFO_TIMEOUT,
    )
    if not isinstance(result, dict):
        raise MoonrakerError("/server/files/metadata returned something other than an object")
    return FileEstimate(
        estimated_time=_float(result.get("estimated_time")), filament_total=_float(result.get("filament_total"))
    )


def _object(objects: dict[str, Any], name: str) -> dict[str, Any]:
    value = objects.get(name)
    return value if isinstance(value, dict) else {}


def _heater(objects: dict[str, Any], name: str) -> tuple[float | None, float | None] | None:
    heater = objects.get(name)
    if not isinstance(heater, dict):
        return None
    return _float(heater.get("temperature")), _float(heater.get("target"))


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _float(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None
