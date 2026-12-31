"""What is greyed out, with the reason, while a category is renamed or merged.

Every control below starts something that reads or changes a library's
folders, and the server refuses each of them while something holds the
libraries alone (LibraryLock.take_alone, start_reading). This is the
half a person sees: the top bar, which every page draws again every few
seconds, carries the reason and this list, and base.html greys out what
the list finds on the page, a pop-up's included, until the bar stops
carrying them. Each is named by where it leads, so a button is not
marked on its own page, and one drawn later by a redraw is found as
well.

The other way round, what needs every library alone (`data-needs-alone`:
*Rename…* and *Merge…* on the Categories page) is greyed out while
anything holds or reads one.
"""

from __future__ import annotations

from omnichest3d.webui.library_lock import not_while

_PACK_FORMS = ("rename", "revert-name", "read-again", "delete", "delete-models", "delete-folder", "move-folders")

#: CSS selectors.
WHILE_HELD = (
    # The Import page: Prepare, Run… and its Continue, and each row's
    # Category box, whose list of names is changing.
    'form[action="/admin/import/precheck"] button',
    'a[href="/admin/import/run/confirm"]',
    'form[action="/admin/import/run"] button',
    'form[action^="/admin/import/units/"][action$="/category"] input[type="text"]',
    'form[action="/admin/import/pack-sets/category"] input[type="text"]',
    # The Libraries pages: adding, refreshing, Clean-up, Rename packs…,
    # forgetting. A library's thumbnails wait by themselves, and
    # dismissing its *ready* touches nothing.
    'form[action^="/admin/libraries"]:not([action*="/thumbnails"]):not([action*="/ready/"]) button',
    'a.button[href^="/admin/libraries/add"]',
    'a.button[href^="/admin/libraries/"][href$="/cleanup"]',
    'a.button[href^="/admin/libraries/"][href$="/names"]',
    'a.button[href^="/admin/libraries/"][href*="/forget"]',
    # The Prints page's scan.
    'form[action="/admin/print-archive/scan"] button',
    # A pack's own page, and the pages it opens.
    *(f'form[action^="/packs/"][action$="/{what}"] button' for what in _PACK_FORMS),
    'a.button[href^="/packs/"][href$="/rename"]',
    'a.button[href^="/packs/"][href$="/delete/confirm"]',
    'a[href^="/packs/"][href*="/delete-folder?"]',
    'button[formaction^="/packs/"][formaction$="/delete-models"]',
    'button[formaction^="/packs/"][formaction$="/move-folders"]',
    # Several packs at once: the pack list's, and the pages it opens.
    'a.button[href^="/admin/packs/category"]',
    'a.button[href^="/admin/packs/library"]',
    'button[formaction="/admin/packs/category"]',
    'button[formaction="/admin/packs/library"]',
    'button[formaction="/admin/packs/merge"]',
    'button[formaction="/admin/packs/delete"]',
    'button[formaction="/packs/rename/queue"]',
    'form[action^="/admin/packs/category"] button',
    'form[action="/admin/packs/library"] button',
    'form[action^="/admin/packs/merge"] button',
    'form[action="/admin/packs/delete"] button',
    # Hiding marks a category by the name that is going, and so does a box
    # of the Categories page. Its Move to library… is among those above.
    'form[action="/admin/categories/hidden"] button',
    '.cat-table input[form="category-ticks"]',
)


def attributes(activity) -> dict[str, str]:
    """What the bar carries for base.html, from an activity.Activity:
    nothing while nothing is greyed out."""
    carried = {}
    if activity.alone:
        carried["data-held"] = not_while(activity.alone)
        carried["data-held-for"] = ", ".join(WHILE_HELD)
    if activity.in_use:
        carried["data-in-use"] = not_while(activity.in_use)
    return carried
