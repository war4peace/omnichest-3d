"""What adding a library does by itself, as the pages ask it: the tables
of naming rules and clean-up steps, which Settings has under *New
libraries*, and the steps of *With the wizard…*, which goes through the
same choices for one library.

**The wizard keeps its answers in its own address**, every choice on every
page. Nothing is saved until *Add library* is pressed: a wizard left
half-way leaves nothing behind, Settings never hears of it, and a reload
or the browser's Back shows what was chosen. The choices start as Settings
has them, once: a change there meanwhile reaches the next library.

The steps' own pages (templates/partials/new_library/) know nothing of the
address, so that the setup wizard can use them too.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Collection, Iterable
from dataclasses import dataclass, replace
from urllib.parse import parse_qsl, urlencode

from markupsafe import Markup

from omnichest3d import new_libraries, settings
from omnichest3d.execution import junk
from omnichest3d.naming.sanitize import NameRule
from omnichest3d.new_libraries import Choices
from omnichest3d.planning import pack_renames

#: What each clean-up step does, in a word or two and behind its (i). Markup,
#: written here.
CLEANUP_SAID = {
    "archives": (
        "Unpacks, then deletes archives",
        "Unpacks each archive into its pack, then deletes the archive. If the library already holds every model in "
        "an archive, the archive is deleted without being unpacked. A passworded archive is ignored.",
    ),
    "extensions": (
        "Renames",
        "Corrects a wrong or missing file extension: a model saved as <strong>vase</strong> becomes "
        "<strong>vase.stl</strong>. Fixes files whose date is set in the future (e.g. year 2089).",
    ),
    "junk": (
        "Deletes",
        "Deletes files that are not needed for printing or browsing: Thumbs.db, desktop.ini, unfinished downloads, "
        "Blender backups, material files that no model uses, and empty folders.",
    ),
    "macos": (
        "Deletes",
        "Deletes the hidden files that a Mac adds to folders: .DS_Store, files starting with ._ and __MACOSX "
        "folders. Models are not affected. If you use a Mac, these files might come back, being re-created by Finder.",
    ),
    "compaction": (
        "Moves",
        "Removes a folder level only where a folder holds nothing but a single subfolder, with or without pictures "
        "beside the subfolder. <strong>Dragon Vase / Dragon Vase / files / vase.stl</strong> becomes "
        "<strong>Dragon Vase / vase.stl</strong>. Folders with several subfolders, or with models beside a "
        "subfolder, stay as they are.",
    ),
    "duplicates": (
        "Deletes",
        "Compares the folders of a single pack with each other. If a pack holds the same folder twice, the second "
        "copy is deleted: <strong>Dragon Vase / files</strong> stays, <strong>Dragon Vase / files (copy)</strong> is "
        "deleted. Models that are also in other packs do not count as copies here.",
    ),
    "pairs": (
        "Deletes",
        "If two packs hold exactly the same models, a single pack stays and the other pack is deleted. Tags, marks "
        "and extra pictures of the deleted pack move to the pack that stays. A pack that shares only some models with "
        "other packs, such as your own selection of flowers, is never changed.",
    ),
    "windows_names": (
        "Renames",
        "Replaces characters that Windows does not allow in file and folder names: <strong>Cube?.stl</strong> becomes "
        "<strong>Cube_.stl</strong>.",
    ),
}


def naming_rules(checked: Collection[NameRule], *, on: bool) -> dict:
    """The naming rules for new libraries, each with a name before and
    after; `on` is whether the packs are renamed at all, without which the
    boxes are kept and cannot be changed."""
    return {
        "rules_on": on,
        "naming_rules": [
            {
                "value": rule.value,
                "label": pack_renames.RULE_LABELS[rule],
                "shown": pack_renames.RULES_SHOWN[rule],
                "checked": rule in checked,
            }
            for rule in NameRule
        ],
    }


def cleanup_steps(checked: Collection[str], modelless: str) -> dict:
    """The clean-up steps for new libraries, and what becomes of the packs
    with no model."""
    return {
        "cleanup_steps": [
            {
                "key": key,
                "title": new_libraries.CLEANUP_TITLES[key],
                "does": CLEANUP_SAID[key][0],
                "help": Markup(CLEANUP_SAID[key][1]),
                "checked": key in checked,
            }
            for key in settings.CLEANUP_STEPS
        ],
        "modelless": modelless,
        "modelless_choices": [
            (value, junk.MODELLESS_LABELS[junk.Modelless(value)]) for value in settings.MODELLESS_CHOICES
        ],
    }


# --- With the wizard… ---

WIZARD = "/admin/libraries/add/wizard"


@dataclass(frozen=True)
class Step:
    key: str
    title: str


COVERS = Step("covers", "Covers and thumbnails")
NAMES = Step("names", "Naming rules")
CLEANUP = Step("cleanup", "Clean-up")
MONITORING = Step("monitoring", "Monitoring")
LIBRARY = Step("library", "Library")

# The setup wizard's own (webui/routes_setup.py).
ACCOUNT = Step("account", "Admin account")
THEME = Step("theme", "Theme")
USERS = Step("users", "Other user accounts")
FOLDERS = Step("folders", "Folders")
BACKUPS = Step("backups", "Backups")
FIRST_LIBRARY = Step("library", "First library")


def steps(*, monitors: bool) -> tuple[Step, ...]:
    """The wizard's steps, in order. Only a Docker install monitors
    libraries."""
    return (COVERS, NAMES, CLEANUP, *((MONITORING,) if monitors else ()), LIBRARY)


def setup_steps(*, monitors: bool, first: bool) -> tuple[Step, ...]:
    """The setup wizard's, which holds the wizard's own. `first` is
    whether the tool is being set up for the first time."""
    *middle, _ = steps(monitors=monitors)
    return (ACCOUNT, THEME, USERS, FOLDERS, *middle, BACKUPS, FIRST_LIBRARY if first else LIBRARY)


#: Each choice's name in the address, the setting whose values it takes,
#: and its place in Choices.
_FIELDS = (
    ("thumbnails", settings.NEW_LIBRARY_THUMBNAILS, "draw_thumbnails"),
    ("rename", settings.NEW_LIBRARY_RENAME, "rename_packs"),
    ("rules", settings.NEW_LIBRARY_RULES, "rules"),
    ("cleanup", settings.NEW_LIBRARY_CLEANUP, "cleanup"),
    ("modelless", settings.NEW_LIBRARY_MODELLESS, "modelless"),
    ("monitored", settings.NEW_LIBRARY_MONITORED, "monitored"),
)
#: Those a person checks any number of. The others have one value, and the
#: last one sent wins: a check box sends "off" before its own "on".
_SEVERAL = ("rules", "cleanup")


def carried(chosen: Choices) -> dict[str, str]:
    """Every choice as the address and the pages' forms carry it."""
    rules = [rule for rule in NameRule if rule in chosen.rules]
    return {
        name: setting.text(rules if name == "rules" else getattr(chosen, place)) for name, setting, place in _FIELDS
    }


def chosen_in(fields: Iterable[tuple[str, str]], start: Choices) -> Choices:
    """`start` with what `fields` say of each choice they name.
    settings.SettingRefused for a value no page offers."""
    sent: dict[str, list[str]] = {}
    for name, value in fields:
        sent.setdefault(name, []).append(value)
    said = {}
    for name, setting, place in _FIELDS:
        if name in sent:
            value = setting.parse(",".join(sent[name]) if name in _SEVERAL else sent[name][-1])
            said[place] = frozenset(value) if name == "rules" else value
    return replace(start, **said)


def save(conn: sqlite3.Connection, fields: Iterable[tuple[str, str]], *, user_id: int | None) -> None:
    """The choices `fields` name, kept in Settings: only those that are
    not in force already, so one left as it starts is not written down.
    settings.SettingRefused, with nothing saved, for a value no page
    offers."""
    fields = list(fields)
    now = new_libraries.choices(conn)
    asked = carried(chosen_in(fields, now))
    before = carried(now)
    for name, setting, _ in _FIELDS:
        if asked[name] != before[name]:
            settings.save(conn, setting, asked[name], user_id=user_id)


def any_chosen(fields: Iterable[tuple[str, str]]) -> bool:
    names = {name for name, _, _ in _FIELDS}
    return any(name in names for name, _ in fields)


def address(path: str, step: Step, chosen: Choices) -> str:
    return f"{WIZARD}?{urlencode({'path': path, 'step': step.key, **carried(chosen)})}"


def address_with_path(query: str, path: str) -> str:
    """The wizard's last step, with the choices of `query` and the folder
    at `path`: where Browse… comes back to. The page checks the choices."""
    names = {name for name, _, _ in _FIELDS}
    kept = [(name, value) for name, value in parse_qsl(query, keep_blank_values=True) if name in names]
    return f"{WIZARD}?{urlencode([('path', path), ('step', LIBRARY.key), *kept])}"
