"""Shared Jinja2Templates instance - its own module so both app.py and
the route modules can import it without a circular import."""

from __future__ import annotations

import logging
from pathlib import Path

import jinja2
from fastapi import Request, Response
from fastapi.templating import Jinja2Templates

from omnichest3d import library_db, version
from omnichest3d.rendering import integrity
from omnichest3d.webui.http_cache import versioned
from omnichest3d.webui import (
    activity,
    colour_matches,
    date_formats,
    greyed,
    helper_updates,
    manual,
    notices,
    polling,
    printer_view,
    themes,
    times_ago,
    tool_warnings,
)
from omnichest3d.webui.auth import csrf_token_for, set_csrf_cookie
from omnichest3d.webui.static_assets import static_url

logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).parent / "templates"


def build_templates(directory: Path) -> Jinja2Templates:
    """The environment Starlette would build from `directory`, with three
    settings of ours.

    `trim_blocks` and `lstrip_blocks`. A page is one row per model now
    that the pack page pages, and Jinja's default is to keep the newline
    after every block tag and the indentation before it - which on 200
    rows of an eight-branch row template is real bytes for nothing. Both
    settings only ever remove whitespace that surrounds a `{% %}` tag;
    text and `{{ }}` output are untouched.

    No `auto_reload`, and a cache that never drops a template. The server
    runs from the checkout, and Jinja's default re-reads a template the
    moment it changes on disk, while the Python that passes it its values
    waits for a restart - so a commit whose template reads a new value
    would answer 500 for its page until then. A running server serves the
    templates it started with, like its code, and a restart brings both.
    Jinja's default cache holds 400 and re-reads from disk whatever it
    drops, so it is unbounded: there is one entry per template file.
    """
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(directory)),
        autoescape=jinja2.select_autoescape(),
        trim_blocks=True,
        lstrip_blocks=True,
        auto_reload=False,
        cache_size=-1,
    )
    # A picture's address with the moment it was drawn, for the
    # templates that name a thumbnail or a cover.
    env.globals["versioned"] = versioned
    # A script's or the stylesheet's address with its content in it
    # (webui/static_assets.py), for every template that names one.
    env.globals["static_url"] = static_url
    env.globals["corrupted_title"] = corrupted_title
    # Beside the title of every page (omnichest3d/version.py).
    env.globals["tool_version"] = version.shown()
    # Where the ? of the top bar leads (webui/manual.py).
    env.globals["help_address"] = manual.address_for
    # The theme a page is drawn in, and the top bar's menu of them.
    env.globals["themes"] = themes.THEMES
    env.globals["theme_of"] = themes.theme_of
    # How it writes a date, and the menu's list of formats.
    env.globals["date_formats"] = date_formats.FORMATS
    env.globals["date_format_of"] = date_formats.format_of
    # A time ago, its date and time under the pointer, and the words
    # alone (webui/times_ago.py).
    env.globals["ago"] = times_ago.ago
    env.globals["ago_words"] = times_ago.words
    # An element that asks for itself again: its id, the redraw's marker
    # and its poll (webui/polling.py).
    env.globals["polled"] = polling.polled
    # How opaque a model's 3D view draws one of the file's colors.
    env.globals["file_opacity"] = colour_matches.file_opacity
    # What the top bar greys out, and why (webui/greyed.py).
    env.globals["greyed_out"] = greyed.attributes
    # A printer whose key a copy of the database left out.
    env.globals["key_left_out"] = library_db.moonraker_key_left_out
    # The printers a model can be marked as printed on, by where they
    # stand (webui/printer_view.py).
    env.globals["printer_choices"] = printer_view.picker
    # What the Printers page's List writes of a printer.
    env.globals["printer_place"] = printer_view.place
    env.globals["printer_made"] = printer_view.made
    env.globals["printer_technology"] = printer_view.technology
    env.globals["printer_size"] = printer_view.size
    # The progress control every page's top bar draws
    # (webui/activity.py): a function, so only a page that draws the bar
    # - one with an account - works it out, and from the app the request
    # came to. The tool's warnings ride on it (webui/tool_warnings.py),
    # drawn before it.
    return Jinja2Templates(env=env, context_processors=[_activity_now, _helper_updates])


def _activity_now(request) -> dict:
    state = getattr(request.app, "state", None)
    return {
        "activity_now": lambda: activity.snapshot(state),
        "warnings_now": lambda: tool_warnings.of(state).listed(),
        # The Spoolman address in force, as the heartbeat follows it, for
        # the menu's Filaments (webui/spoolman_watch.py): no database read
        # on every page.
        "spoolman_address": lambda: _spoolman_address(state),
    }


def _spoolman_address(state) -> str:
    watch = getattr(state, "spoolman_watch", None)
    return watch.address if watch is not None else ""


def _helper_updates(request) -> dict:
    """`helper_updates(user)`: the computers whose helper is older than the
    one this server offers, for the bell in the top bar
    (partials/activity_bar.html): the account's own, and an admin's every
    account's. Asked only when the bar is drawn."""

    def listed(user) -> list[helper_updates.Outdated]:
        config = getattr(getattr(request.app, "state", None), "config", None)
        try:
            user_id, role = user["user_id"], user["role"]
        except (KeyError, IndexError, TypeError):
            return []
        if config is None:
            return []
        return helper_updates.for_bell(config.database_path, user_id, every_account=role == "admin")

    return {"helper_updates": listed}


def corrupted_title(kind: str, detail: str) -> str:
    """A corrupted model's verdict as a sentence, for the pack page:
    *Damaged: 728,748 of its 838,940 triangles are sound.*"""
    label = integrity.LABELS[kind]
    label = label[0].upper() + label[1:]
    return f"{label}: {detail}." if detail else f"{label}."


def load_every_template(templates: Jinja2Templates) -> None:
    """Compile every template now, so a page nobody has opened yet is also
    the one the server started with - Jinja otherwise reads each template
    the first time it is asked for, which can be after an edit.

    A template that does not compile is logged and left out, and its page
    fails when asked for, exactly as before. A server that would not start
    over one broken page would be a worse problem than the page."""
    for name in templates.env.list_templates():
        try:
            templates.env.get_template(name)
        except jinja2.TemplateError:
            logger.exception("the template %s does not compile; its page will fail until it is fixed", name)


templates = build_templates(TEMPLATES_DIR)


def render(request: Request, template: str, context: dict, status_code: int = 200) -> Response:
    """Every template the WebUI draws, drawn here: with the request's CSRF token
    in its context, for its forms, and the cookie that token is checked against
    set on the answer.

    Six routers each had this function as their own `_render`, and five
    routes drew a template and set the cookie by hand; a page drawn
    without the token has forms that are refused, and one that minted a
    token without setting the cookie had forms that never matched it.
    tests/unit/test_webui_cookies.py fails if a template is drawn, or
    the token cookie set, anywhere else.

    And the cookie of a press's message this page took, cleared
    (webui/notices.py).
    """
    token = csrf_token_for(request)
    response = templates.TemplateResponse(request, template, {**context, "csrf_token": token}, status_code=status_code)
    set_csrf_cookie(request, response, token)
    notices.clear_taken(request, response)
    return response
