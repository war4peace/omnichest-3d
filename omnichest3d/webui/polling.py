"""An element that asks for itself again (architecture.md, "Keeping a
page current").

Every polled element is written by `polled`: a job's panel, the Libraries
tab, a clean-up step's body, the wizard's steps, the Pack names card, the
top bar's progress control, Open's status, a printer's status, a
pre-check's Delete now cell, a pack page's thumbnail cell while its
model is drawn, Admin -> Database's copies and what came of the
daily one while one is made, the
Filaments page's line about Spoolman, and a category's rename
or merge. It gives the element

- its id, by which base.html finds an answer's element and the copy it
  compares it with;
- the marker `data-redraw="changed"`, so that base.html replaces only the
  elements whose markup changed and text selected in the rest stays
  selected;
- while `when` holds, `hx-get`, `hx-trigger`, `hx-target` and `hx-swap`
  together, and none of them otherwise. A leftover `hx-get` alone takes
  htmx's default trigger, a click, so every click in the element - the
  one that ends a text selection too - swapped it; and an element
  without `hx-target` takes its target from the nearest ancestor that
  names one.

base.html writes the dates and shows a job log's end in whatever it
draws, so a polled element needs nothing else.

Imports nothing of the project's: report/render.py writes the Delete now
cell with it.
"""

from __future__ import annotations

from markupsafe import Markup, escape


def polled(element_id: str, url: str, every: str = "3s", *, when: object = True, also: str = "") -> Markup:
    """The attributes of an element that asks `url` for itself `every`
    while `when` holds; `also` is a second trigger ("activity-changed
    from:body"). Written inside the element's opening tag:
    `<div {{ polled('job-status', '/admin/import', when=running) }}>`."""
    written = f'id="{escape(element_id)}" data-redraw="changed"'
    if when:
        trigger = f"every {every}, {also}" if also else f"every {every}"
        written += f' hx-get="{escape(url)}" hx-trigger="{escape(trigger)}" hx-target="this" hx-swap="outerHTML"'
    return Markup(written)
