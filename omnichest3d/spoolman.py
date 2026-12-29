"""Reading a household's Spoolman, and writing nothing into it but the
setup's fields.

architecture.md, "Reading Spoolman". A connected Spoolman is the source
of truth for the household's filament: the tool reads it, sends the
admin there to change anything, and writes into it once, when an admin
presses the setup button that adds the tool's own fields. The numbers
here were measured on Spoolman 0.27.1.

THE LISTS ARE THE POINT OF THIS MODULE, as `READ_ONLY_PATHS` is
moonraker.py's. `READ_PATHS` names every path this module will GET, and
`SETUP_FIELDS` every field it will add: the one write is
`POST /api/v1/field/{filament|spool}/{key}` for a key on that list, and
anything else is refused before a socket is opened. Spoolman takes the
same POST as "change this field" when the key exists, so the setup
asks first and posts only the keys Spoolman lacks; a field a household
already has, under one of these keys or any other, is never touched.

The address is typed by an admin, so the rules moonraker.py keeps for a
printer's address hold here too, for the same reasons: no redirect is
followed and no proxy from the environment is used (whatever answers at
a mistyped address must not send the server elsewhere), and what comes
back is read through a size cap and a deadline that holds the headers as
well as the body (omnichest3d/http_deadline.py). A field whose key is
not text is no field. Stdlib only.

TWO FAILURES, KEPT APART. `SpoolmanUnreachable` (refused, no route, DNS,
timeout) is a normal outcome: a Spoolman that is off. It is a subclass
of `SpoolmanError` (something answered, but not as Spoolman does), which
carries the HTTP status when there was one, so the page can name a login
it cannot give apart from an address that is not a Spoolman. Neither
message ever carries a response body.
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

API = "/api/v1"

#: Every path this module will GET: Admin -> Settings' look, the
#: heartbeat's `health`, and the Filaments page's full read. Spoolman
#: answers a path with a trailing `/` with a redirect, which this module
#: refuses, so none has one.
READ_PATHS = frozenset(
    f"{API}/{path}"
    for path in ("info", "health", "filament", "spool", "field/filament", "field/spool", "setting/currency")
)

#: The kinds of record the setup adds fields to.
ENTITIES = ("filament", "spool")

#: A connection gives up after this. Measured: an address with nothing
#: on it gave up at 3,003 ms; a closed port is refused at once; every
#: read the tool makes answered in under 20 ms.
TIMEOUT = 3.0

#: The most an answer may hold. 72 spools came to 45.1 KB, about 630
#: bytes a spool, so this is some 100,000 spools; everything else is a
#: few hundred bytes.
MAX_RESPONSE_BYTES = 64 * 1024 * 1024

#: How long a whole request may take, from its making to the last byte of
#: its answer: urllib's timeout is per socket operation, so headers sent a
#: line at a time, or a body a byte at a time, would otherwise hold a
#: server thread for as long as they went on.
READ_DEADLINE = 30.0


@dataclass(frozen=True)
class SetupField:
    """One of the tool's fields, as the setup adds it to Spoolman."""

    entity: str
    key: str
    #: The name Spoolman shows, and the page lists.
    name: str
    #: Spoolman's field type: text, boolean, datetime or choice.
    field_type: str
    choices: tuple[str, ...] = ()
    #: What Spoolman's own Add spools form fills in; None for nothing.
    #: It is only that: a spool made another way, or before the setup,
    #: has no value, which the tool reads as the default.
    default: str | None = None

    def body(self, order: int) -> dict[str, Any]:
        """The definition Spoolman takes, at `order` among its kind."""
        body: dict[str, Any] = {"name": self.name, "field_type": self.field_type, "order": order}
        if self.choices:
            body["choices"] = list(self.choices)
            body["multi_choice"] = False
        if self.default is not None:
            # Spoolman keeps every value as JSON text, a default too.
            body["default_value"] = json.dumps(self.default)
        return body


#: The families Color family offers. An admin adds more in Spoolman's
#: own settings for the field.
COLOUR_FAMILIES = (
    "Black", "White", "Gray", "Silver", "Beige", "Brown", "Red", "Pink", "Orange",
    "Yellow", "Gold", "Bronze", "Green", "Blue", "Violet", "Purple", "Clear", "Multicolor",
)  # fmt: skip

#: The tool's fields, in the order Spoolman shows them. `omnichest_` keys,
#: so none takes the name a household gave a field of its own.
SETUP_FIELDS = (
    SetupField("filament", "omnichest_color_family", "Color family", "choice", COLOUR_FAMILIES),
    SetupField("filament", "omnichest_url", "Maker's page", "text"),
    SetupField("filament", "omnichest_dry_first", "Dry first", "boolean"),
    SetupField("spool", "omnichest_state", "State", "choice", ("Ordered", "Unopened", "Opened")),
    SetupField("spool", "omnichest_format", "Format", "choice", ("Spool", "Refill", "Sample"), default="Spool"),
    SetupField("spool", "omnichest_dry_first", "Dry first", "boolean"),
    SetupField("spool", "omnichest_shop", "Shop", "text"),
    SetupField("spool", "omnichest_bought", "Date bought", "datetime"),
    SetupField("spool", "omnichest_emptied", "Emptied", "datetime"),
)
_SETUP_BY_KEY = {(field.entity, field.key): field for field in SETUP_FIELDS}


class SpoolmanError(Exception):
    """Something answered, but not with what was asked for."""

    def __init__(self, message: str, *, status: int | None = None, redirect: bool = False):
        super().__init__(message)
        #: The HTTP status it answered with, when it answered with one.
        self.status = status
        #: It answered with a redirect, which is never followed.
        self.redirect = redirect


class SpoolmanUnreachable(SpoolmanError):
    """Nothing answered at that address. Usually: Spoolman is off."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Turns every redirect into the HTTPError it would otherwise have
    followed, so _send can refuse it by status."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


#: The one opener everything goes through: no redirects, no proxy from
#: the environment, and each request held to its deadline.
_OPENER = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}), *http_deadline.HANDLERS)


def normalize_url(raw: str) -> str:
    """The address to store for a Spoolman, "" for none, or ValueError
    with the reason, worded for the box it was typed into.

    A missing scheme becomes `http://`, which is what Spoolman speaks on a
    LAN. What follows the address in a browser's bar (`/?sel=spool:24`)
    is dropped, and so is `/api/v1`, for an address copied from Spoolman's
    API page. A path before them stays: Spoolman can be served under one.
    """
    text = raw.strip()
    if not text:
        return ""
    if "://" not in text:
        text = f"http://{text}"
    parts = urllib.parse.urlsplit(text)
    if parts.scheme not in ("http", "https"):
        raise ValueError("a Spoolman address starts with http:// or https://")
    if not parts.hostname:
        raise ValueError("there is no computer's name or address in it")
    if parts.username is not None or parts.password is not None:
        raise ValueError("the tool cannot log in to a Spoolman, so the address holds no user name or password")
    try:
        _ = parts.port  # raises on a port that is not a number
    except ValueError:
        raise ValueError("its port is not a number from 1 to 65535") from None
    path = parts.path.rstrip("/")
    if path.endswith(API):
        path = path[: -len(API)].rstrip("/")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def _send(
    base_url: str, method: str, path: str, *, params: dict[str, Any] | None = None, body: Any = None
) -> tuple[Any, http.client.HTTPMessage]:
    """One request, already checked against the lists: its JSON and its
    headers."""
    url = f"{base_url}{path}"
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    data = None if body is None else json.dumps(body).encode()
    request = http_deadline.Request(url, data=data, method=method, seconds=READ_DEADLINE)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    logger.debug("%s %s%s", method, base_url, path)
    try:
        with _OPENER.open(request, timeout=TIMEOUT) as response:
            raw = _read_capped(response, path)
            headers = response.headers
    # HTTPError first: it is a URLError, and a URLError is an OSError.
    except urllib.error.HTTPError as e:
        e.close()
        if 300 <= e.code < 400:
            raise SpoolmanError(f"{path} answered with a redirect, which is never followed",
                                status=e.code, redirect=True) from None
        raise SpoolmanError(f"{path} answered HTTP {e.code}", status=e.code) from None
    except urllib.error.URLError as e:
        raise SpoolmanUnreachable(f"{base_url} did not answer ({e.reason})") from None
    except http_deadline.TooSlow:
        raise SpoolmanUnreachable(f"{path} took longer than {READ_DEADLINE:g} s to answer") from None
    except (OSError, http.client.HTTPException) as e:
        raise SpoolmanUnreachable(f"{base_url} stopped answering ({type(e).__name__})") from None
    try:
        return json.loads(raw), headers
    # RecursionError: JSON nested deeper than the parser goes.
    except (ValueError, RecursionError):
        raise SpoolmanError(f"{path} did not return JSON") from None


def _read_capped(response: Any, path: str) -> bytes:
    """The body, or SpoolmanError past MAX_RESPONSE_BYTES. `read1` returns
    what one socket read brings, so the cap is checked between reads; the
    request's deadline holds each of them."""
    chunks: list[bytes] = []
    received = 0
    while True:
        chunk = response.read1(64 * 1024)
        if not chunk:
            return b"".join(chunks)
        received += len(chunk)
        if received > MAX_RESPONSE_BYTES:
            raise SpoolmanError(f"{path} returned more than {MAX_RESPONSE_BYTES:,} bytes")
        chunks.append(chunk)


def get(base_url: str, path: str, *, params: dict[str, Any] | None = None) -> tuple[Any, http.client.HTTPMessage]:
    """GET one path on READ_PATHS: its JSON and its headers."""
    if path not in READ_PATHS:
        raise ValueError(f"{path} is not a path this module reads (see READ_PATHS)")
    return _send(base_url, "GET", path, params=params)


def fetch_info(base_url: str) -> dict[str, Any]:
    """What Spoolman says about itself; the tool uses its `version`."""
    info, _ = get(base_url, f"{API}/info")
    if not isinstance(info, dict):
        raise SpoolmanError(f"{API}/info returned something other than an object")
    return info


def _count(base_url: str, path: str, params: dict[str, Any]) -> int:
    """How many records `path` holds. Spoolman says so in X-Total-Count,
    so one record is asked for; one that does not say is counted whole."""
    records, headers = get(base_url, path, params={**params, "limit": 1})
    total = headers.get("X-Total-Count")
    if total is not None and total.isdigit():
        return int(total)
    records, _ = get(base_url, path, params=params)
    if not isinstance(records, list):
        raise SpoolmanError(f"{path} returned something other than a list")
    return len(records)


def count_filaments(base_url: str) -> int:
    return _count(base_url, f"{API}/filament", {})


def count_spools(base_url: str) -> int:
    """Every spool, those archived in Spoolman too: the page shows them as
    Empty."""
    return _count(base_url, f"{API}/spool", {"allow_archived": "true"})


def fetch_fields(base_url: str, entity: str) -> list[dict[str, Any]]:
    """The fields Spoolman holds for `entity`, a household's own included.
    One that is not an object, or whose key is not text, is no field: a
    key is what the setup and the page look a field up by."""
    if entity not in ENTITIES:
        raise ValueError(f"{entity} is not a kind of record the tool reads fields of")
    fields, _ = get(base_url, f"{API}/field/{entity}")
    if not isinstance(fields, list):
        raise SpoolmanError(f"{API}/field/{entity} returned something other than a list")
    return [field for field in fields if isinstance(field, dict) and isinstance(field.get("key"), str)]


def add_field(base_url: str, entity: str, key: str, *, order: int) -> None:
    """The one write: add the field SETUP_FIELDS defines under `key`, as
    it defines it. Any other key or kind is refused before a socket is
    opened."""
    field = _SETUP_BY_KEY.get((entity, key))
    if field is None:
        raise ValueError(f"{entity} field {key} is not one the setup adds (see SETUP_FIELDS)")
    _send(base_url, "POST", f"{API}/field/{entity}/{key}", body=field.body(order))


@dataclass(frozen=True)
class Fields:
    """Which of the tool's fields a Spoolman has."""

    present: tuple[SetupField, ...]
    missing: tuple[SetupField, ...]


def tool_fields(base_url: str) -> Fields:
    """Asked of Spoolman each time, never remembered: an admin may add or
    delete a field in Spoolman at any moment."""
    keys = {entity: {field.get("key") for field in fetch_fields(base_url, entity)} for entity in ENTITIES}
    present = tuple(field for field in SETUP_FIELDS if field.key in keys[field.entity])
    missing = tuple(field for field in SETUP_FIELDS if field.key not in keys[field.entity])
    return Fields(present=present, missing=missing)


@dataclass(frozen=True)
class SetupResult:
    added: tuple[SetupField, ...]
    #: The fields Spoolman refused, each with what it answered.
    refused: tuple[tuple[SetupField, SpoolmanError], ...]


def run_setup(base_url: str) -> SetupResult:
    """Add every one of the tool's fields this Spoolman lacks, and nothing
    else. What it has is asked again here, not taken from the page the
    button was on, so a field added since in Spoolman is left alone. A
    field placed after the fields its kind already has, so a household's
    own stay where they were. Each one added is logged."""
    existing = {entity: fetch_fields(base_url, entity) for entity in ENTITIES}
    added: list[SetupField] = []
    refused: list[tuple[SetupField, SpoolmanError]] = []
    for entity in ENTITIES:
        keys = {field.get("key") for field in existing[entity]}
        orders = [field["order"] for field in existing[entity] if isinstance(field.get("order"), int)]
        order = max(orders, default=-1) + 1
        for field in SETUP_FIELDS:
            if field.entity != entity or field.key in keys:
                continue
            try:
                add_field(base_url, entity, field.key, order=order)
            except SpoolmanUnreachable:
                raise
            except SpoolmanError as exc:
                logger.warning("The Spoolman setup could not add %s (%s) on %ss: %s",
                               field.name, field.key, entity, exc)
                refused.append((field, exc))
                continue
            logger.info("The Spoolman setup added %s (%s) on %ss at %s", field.name, field.key, entity, base_url)
            added.append(field)
            order += 1
    return SetupResult(added=tuple(added), refused=tuple(refused))


@dataclass(frozen=True)
class Inventory:
    """Everything the Filaments page shows, as one read of Spoolman gives
    it: Spoolman's records as it sends them, which webui/filament_list.py
    reads."""

    version: str
    filaments: tuple[dict[str, Any], ...]
    #: Every spool, the archived ones too: the page shows them as Empty.
    spools: tuple[dict[str, Any], ...]
    #: The field definitions of each kind, a household's own included.
    filament_fields: tuple[dict[str, Any], ...]
    spool_fields: tuple[dict[str, Any], ...]
    #: Spoolman's currency ("EUR"); "" from one that keeps none.
    currency: str
    #: False for a Spoolman whose field lists answer 404: one that keeps
    #: no fields of its own, so none of the tool's.
    keeps_fields: bool = True


def _records(base_url: str, path: str, params: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    records, _ = get(base_url, path, params=params)
    if not isinstance(records, list):
        raise SpoolmanError(f"{path} returned something other than a list")
    return tuple(record for record in records if isinstance(record, dict))


def _fields_or_none(base_url: str, entity: str) -> tuple[dict[str, Any], ...] | None:
    try:
        return tuple(fetch_fields(base_url, entity))
    except SpoolmanError as exc:
        if exc.status != 404:
            raise
        return None


def _currency(base_url: str) -> str:
    try:
        setting, _ = get(base_url, f"{API}/setting/currency")
    except SpoolmanError as exc:
        if exc.status != 404:
            raise
        return ""
    raw = setting.get("value") if isinstance(setting, dict) else None
    try:
        value = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        return ""
    return value if isinstance(value, str) else ""


def read_inventory(base_url: str) -> Inventory:
    """One full read: what Spoolman is, every filament, every spool with
    the archived ones, both field lists and the currency. About 30 ms
    together on 68 filaments and 72 spools. A field list or a currency
    that answers 404 is read as none; any other failure is the read's."""
    info = fetch_info(base_url)
    filaments = _records(base_url, f"{API}/filament", {})
    spools = _records(base_url, f"{API}/spool", {"allow_archived": "true"})
    filament_fields = _fields_or_none(base_url, "filament")
    spool_fields = _fields_or_none(base_url, "spool")
    return Inventory(
        version=str(info.get("version") or ""),
        filaments=filaments,
        spools=spools,
        filament_fields=filament_fields or (),
        spool_fields=spool_fields or (),
        currency=_currency(base_url),
        keeps_fields=filament_fields is not None and spool_fields is not None,
    )


@dataclass(frozen=True)
class Look:
    """What a Spoolman answers, for Admin → Settings."""

    version: str
    filaments: int
    spools: int
    #: None when this Spoolman keeps no fields of its own (the page names
    #: what an older one lacks rather than refusing it).
    fields: Fields | None


def look(base_url: str) -> Look:
    """Ask a Spoolman what it is and holds. SpoolmanUnreachable when
    nothing answers; SpoolmanError when something answers that is not a
    Spoolman this tool can read."""
    info = fetch_info(base_url)
    version = str(info.get("version") or "")
    filaments = count_filaments(base_url)
    spools = count_spools(base_url)
    try:
        fields = tool_fields(base_url)
    except SpoolmanError as exc:
        if exc.status != 404:
            raise
        fields = None
    return Look(version=version, filaments=filaments, spools=spools, fields=fields)
