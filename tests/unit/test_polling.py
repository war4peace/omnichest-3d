"""An element that asks for itself again (webui/polling.py): its id, the
redraw's marker, and its four hx-* attributes together or none of them."""

from __future__ import annotations

import re
from pathlib import Path

from markupsafe import Markup

from omnichest3d.webui import polling

from omnichest3d.webui.polling import polled
from omnichest3d.webui.templating import templates

_FOUR = ("hx-get=", "hx-trigger=", "hx-target=", "hx-swap=")


def test_while_it_polls_it_carries_all_four_attributes_its_id_and_the_marker():
    written = polled("job-status", "/admin/import")

    assert isinstance(written, Markup)
    assert written == (
        'id="job-status" data-redraw="changed" hx-get="/admin/import" hx-trigger="every 3s"'
        ' hx-target="this" hx-swap="outerHTML"'
    )


def test_once_it_stops_none_of_the_four_is_left_and_its_id_and_marker_stay():
    """A leftover hx-get alone takes htmx's default trigger, a click: every
    click in the panel, the one ending a text selection too, swapped it."""
    for when in (False, None, 0, ""):
        written = polled("job-status", "/admin/import", when=when)

        assert written == 'id="job-status" data-redraw="changed"'
        assert not any(attribute in written for attribute in _FOUR)


def test_its_interval_and_a_second_trigger():
    assert 'hx-trigger="every 1s"' in polled("open-request-x", "/open-requests/x", "1s")
    written = polled("activity", "/activity", "30s", also="activity-changed from:body")
    assert 'hx-trigger="every 30s, activity-changed from:body"' in written


def test_what_it_writes_is_escaped():
    written = polled('a"b', "/admin/libraries/status?library=1&x=<y>")

    assert 'id="a&#34;b"' in written
    assert 'hx-get="/admin/libraries/status?library=1&amp;x=&lt;y&gt;"' in written


def test_a_template_writes_it_inside_the_tag():
    page = templates.env.from_string(
        "<div {{ polled('import-status', '/admin/libraries/status?library=' ~ n, when=running) }}>"
    )

    assert page.render(n=1, running=True) == (
        '<div id="import-status" data-redraw="changed" hx-get="/admin/libraries/status?library=1"'
        ' hx-trigger="every 3s" hx-target="this" hx-swap="outerHTML">'
    )
    assert page.render(n=1, running=False) == '<div id="import-status" data-redraw="changed">'


def test_nothing_but_polled_writes_a_poll():
    """Every element that asks for itself again is written by polled: the job panels,
    the Libraries page's four, the progress control, Open's status, a printer's, a
    Delete now cell, a pack page's thumbnail cell while it is drawn, the Filaments
    page's line about Spoolman and the icon of a library's watching. Each rule it
    keeps is one that a panel copied from another can leave out: the four attributes
    together (a leftover hx-get swaps the panel at every click), the dates written at
    the swap (without it a panel blinks at every poll), and the marker. Asserted over
    every template and module, because the failure mode is a new one written by
    copying."""
    package = Path(polling.__file__).resolve().parents[1]
    by_hand = re.compile(r'hx-trigger=\\?"[^"]*\bevery\b')
    found = [
        str(path.relative_to(package))
        for path in sorted(package.rglob("*"))
        if path.suffix in {".html", ".py"} and path.name != "polling.py"
        and by_hand.search(path.read_text(encoding="utf-8", errors="replace"))
    ]
    assert found == [], f"a poll written by hand: {found}"
    templates = package / "webui" / "templates"
    # 15 since the thumbnails' panel went from the Import page: a library's
    # tab draws them. 13 since Reconcile's and Cover Backfill's went too: a
    # library's refresh does their work. 14 with a category's rename, above
    # the Categories page's table. 15 with the Printers page's cards, beside
    # a printer's own panel. 14 since the print history's went: a history
    # reads itself. 15 with the icon of a library's watching, while a look
    # goes through it. 16 with what came of the daily copy, while a copy is
    # made.
    # 17 with the page of a move of packs, until the move is over.
    assert sum("polled(" in path.read_text() for path in templates.rglob("*.html")) == 17
    assert "getAttribute('data-redraw') !== 'changed'" in (templates / "base.html").read_text()
