"""Which guard every route is behind (architecture.md,
"Authentication is mandatory").

The rule the WebUI rests on is that a page or an API call answers only
an authenticated caller, with a short, named list of exceptions. The one
leak a walk by hand found was FastAPI's own `/docs`, `/redoc` and
`/openapi.json`, which were serving the full route map - admin POSTs
included - to anyone who asked.

This is that walk, as code the test suite runs, so the next route added
without a guard fails a test rather than waiting for a review. It is
deliberately structural: it asks what a route DEPENDS on, not what it
answers, because a route that forgets its guard usually answers
perfectly well.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterator

#: The routes that answer without a session, and why each one has to.
#: Anything else with no guard is a defect. `/static` is the mount, not
#: a route: the stylesheet, `viewer.js` and the vendored three.js are
#: served to anyone, which is what a stylesheet is for.
ANONYMOUS_PATHS: dict[str, str] = {
    "/setup": "first run - it creates the first admin, and refuses once one exists",
    **dict.fromkeys(
        (
            "/restore",
            "/restore/copies/{name}/restore",
            "/restore/external/{name}/restore",
            "/restore/import",
            "/restore/uploads/{token}/restore",
            "/restore/uploads/{token}/discard",
        ),
        "first run - a backup restored in place of the first admin, and refused once an account exists",
    ),
    "/login": "the login page and form",
    "/api/helper/v1/hello": "what a helper asks before it has a key: the server's name and version",
    "/api/helper/v1/pairings": "a helper asking for a pairing code",
    "/api/helper/v1/pairings/poll": "the same helper asking whether the code was approved",
    "/api/helper/v1/wait": "authenticates itself against the computer key, on a connection of its own",
    "/computers/helper/OmniChest3D-Helper-Mac.zip": "the Mac helper, for the Terminal command the Computers page "
    "gives, which has no session; it carries no key and does nothing until paired",
    **dict.fromkeys(
        ("/help", "/help/search", "/help/pictures/{name}", "/help/{key}"),
        "the manual, which is public and says nothing of this installation: the user who cannot sign in needs it",
    ),
    "/static": "the stylesheet, the fonts, viewer.js and the vendored three.js",
}

#: The routes that change something without the form's CSRF token, and why
#: each may. Every other POST or DELETE route checks it: the session
#: guards end with `auth.csrf_checked`, and /login, /setup and the first
#: page's restore declare it.
#: These five are the helper's API, which a program calls with its key, or
#: before it has one; it reads no cookie and sets none, so there is
#: nothing a page elsewhere could borrow.
NO_TOKEN_PATHS: dict[str, str] = {
    "/api/helper/v1/pairings": "a helper asking for a pairing code, before it has a key",
    "/api/helper/v1/pairings/poll": "the same helper asking whether the code was approved",
    "/api/helper/v1/wait": "authenticates itself against the computer key",
    "/api/helper/v1/computer": "a helper forgetting its own key, behind that key",
    "/api/helper/v1/requests/{request_id}/result": "a helper answering a request, behind its key",
}

#: The dependencies that ARE the guards, most specific first.
_GUARDS = ("require_admin", "require_user", "require_computer")

#: The dependency that is the CSRF check, and the methods it passes.
_TOKEN_CHECK = "csrf_checked"
_READS = frozenset({"GET", "HEAD"})


@dataclass(frozen=True)
class RouteGuard:
    """One route, and what it is behind."""

    path: str
    methods: tuple[str, ...]
    #: "admin", "user", "computer", or "none".
    guard: str
    endpoint: str
    #: Whether it checks the form's CSRF token on a request that changes
    #: something.
    token: bool = False

    def __str__(self) -> str:
        methods = ",".join(self.methods) or "-"
        return f"{methods} {self.path} ({self.endpoint}): {self.guard}{', token' if self.token else ''}"


def audit(app: Any) -> list[RouteGuard]:
    """Every route the app serves, with the guard it sits behind."""
    return [_describe(route) for route in _walk(app.routes)]


def declared(app: Any) -> list[Any]:
    """Every route the app's routers declare, as FastAPI holds it: with
    its parameters, for a test that asks each route something
    (test_webui_odd_numbers.py)."""
    return [route for route in _walk(app.routes) if hasattr(route, "dependant")]


def unguarded(app: Any) -> list[RouteGuard]:
    """The routes that answer an anonymous caller and are not on the
    list of ones that may."""
    return [route for route in audit(app) if route.guard == "none" and route.path not in ANONYMOUS_PATHS]


def unchecked(app: Any) -> list[RouteGuard]:
    """The routes that change something without checking the form's
    token, and are not on the list of ones that may."""
    return [
        route
        for route in audit(app)
        if set(route.methods) - _READS and not route.token and route.path not in NO_TOKEN_PATHS
    ]


def _walk(routes: Any) -> Iterator[Any]:
    for route in routes:
        if hasattr(route, "dependant"):
            yield route
            continue
        inner = getattr(route, "routes", None) or getattr(
            getattr(route, "original_router", None), "routes", None
        )
        if inner:
            # A router included in the app (FastAPI wraps each one), or
            # a router mounted inside another.
            yield from _walk(inner)
        else:
            # A mounted ASGI app (`/static`), or a route FastAPI adds
            # itself - which is how `/openapi.json` was being served.
            yield route


def _describe(route: Any) -> RouteGuard:
    dependant = getattr(route, "dependant", None)
    names = _dependency_names(dependant, set()) if dependant is not None else set()
    return RouteGuard(
        path=getattr(route, "path", "?"),
        methods=tuple(sorted(getattr(route, "methods", None) or ())),
        guard=_guard(names),
        endpoint=_endpoint(route),
        token=_TOKEN_CHECK in names,
    )


def _guard(names: set[str]) -> str:
    for guard in _GUARDS:
        if guard in names:
            return guard.removeprefix("require_")
    return "none"


def _dependency_names(dependant: Any, seen: set[str]) -> set[str]:
    """Every dependency in the tree, by function name - a guard declared
    on the router, on a parent dependency or on the route itself all
    count, because all three really do run."""
    for sub in dependant.dependencies:
        call = getattr(sub, "call", None)
        if call is not None:
            seen.add(getattr(call, "__name__", ""))
        _dependency_names(sub, seen)
    return seen


def _endpoint(route: Any) -> str:
    endpoint = getattr(route, "endpoint", None)
    if endpoint is None:
        return type(getattr(route, "app", route)).__name__
    module = getattr(endpoint, "__module__", "").rsplit(".", 1)[-1]
    return f"{module}.{getattr(endpoint, '__name__', endpoint)}"
