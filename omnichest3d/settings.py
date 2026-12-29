"""The Settings page's settings: what each one is, where its value comes
from, and how a saved value reaches the code that uses it (architecture.md,
"Settings").

WHERE A VALUE COMES FROM, first answer wins:

  1. the value saved on the Settings page, if one ever was (the
     `settings` table, schema 35);
  2. its OMNICHEST_* environment variable, which only supplies the value the
     page starts from;
  3. its default.

So a value saved on the page goes on applying if the variable is changed
later, and the page names the variable while its value is the one in
force.

A setting that can be turned off has a value that means so (Setting.off),
and the page draws it as a tick box before the number. Unticked, the
number it had is kept under a key of its own, for when it is ticked again.

A saved value takes effect the next time the thing it governs runs. It
is read from the database at that moment - by the web server's jobs and
routes and by an `omnichest3d` command in a terminal alike - rather than
held in the Config the server built at startup, so nothing needs a
restart.

Every setting is one `Setting` in SETTINGS. Its key is both the
`settings` table's key and the Config field a saved value replaces, and
the table holds the same text the page shows, so one parser reads both.
A setting with no variable is set on the page only and is not in Config
at all: it starts from its `default`, and saved_or_default reads it.
"""

from __future__ import annotations

import dataclasses
import math
import os
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from omnichest3d import library_db, spoolman
from omnichest3d.naming.sanitize import NameRule
from omnichest3d.config import (
    DEFAULT_DOWNLOAD_PROBE_SECONDS,
    DEFAULT_RENDER_MEMORY_PERCENT,
    Config,
    max_model_bytes_for,
)

SOURCE_SAVED = "saved"
SOURCE_ENVIRONMENT = "environment"
SOURCE_DEFAULT = "default"


class SettingRefused(ValueError):
    """A value the page will not save, with the reason in the message -
    shown under the box it was typed into, so it reads as UI text."""


@dataclass(frozen=True)
class Setting:
    #: The `settings` table's key, and the Config field a saved value
    #: replaces.
    key: str
    #: The variable that supplies the value the page starts from, or None
    #: for a setting only the page sets - which is then not in Config.
    env: str | None
    #: What was typed (or stored) -> the value, or SettingRefused with the
    #: reason.
    parse: Callable[[str], Any]
    #: The value -> what the page shows and the table stores.
    text: Callable[[Any], str]
    #: Where a page-only setting starts. Config holds the others', and one
    #: with `off` names it here too, for a variable that turns it off.
    default: Any = None
    #: The value that turns the setting off, or None for one that is
    #: always on.
    off: Any = None
    #: What the page answers when `off` is typed in the box while its check
    #: box is on, so that the check box alone turns the setting off; ""
    #: takes it.
    off_typed: str = ""
    #: Refuses (SettingRefused) a value another setting rules out, read
    #: from the table; None where no other one does.
    check: Callable[[sqlite3.Connection, Any], None] | None = None


@dataclass(frozen=True)
class Current:
    """A setting's value in force, and everything the page says about
    where it came from."""

    value: Any
    #: SOURCE_SAVED, SOURCE_ENVIRONMENT or SOURCE_DEFAULT.
    source: str
    #: The variable's value, or the default, whatever is saved.
    starting: Any


def _number(text: str, *, refusal: str, low: float, high: float, strip: str = "") -> float:
    cleaned = str(text).strip()
    if strip and cleaned.lower().endswith(strip):
        cleaned = cleaned[: -len(strip)].strip()
    try:
        value = float(cleaned)
    except ValueError:
        raise SettingRefused(refusal) from None
    if not math.isfinite(value) or value < low or value > high:
        raise SettingRefused(refusal)
    return value


def _from_1_or_off(text: str, *, refusal: str, high: float, strip: str) -> float:
    """A number from 1, or 0: the value that means off, in a variable and in
    the table."""
    value = _number(text, refusal=refusal, low=0, high=high, strip=strip)
    if 0 < value < 1:
        raise SettingRefused(refusal)
    return value


_PERCENT_REFUSED = "Type a number from 1 to 100."
_SECONDS_REFUSED = "Type a number from 1 to 60."


def parse_percent(text: str) -> float:
    """A share of memory: a number from 1 to 100, or 0 for no limit, which
    the page says by its check box."""
    return _from_1_or_off(text, refusal=_PERCENT_REFUSED, high=100, strip="%")


_ON = frozenset({"on", "1", "true", "yes"})
_OFF = frozenset({"off", "0", "false", "no"})


def parse_switch(text: str) -> bool:
    """A checkbox: the page posts "on" or "off"."""
    word = str(text).strip().lower()
    if word in _ON:
        return True
    if word in _OFF:
        return False
    raise SettingRefused("this is either on or off")


def parse_seconds(text: str) -> float:
    """How long the pre-check watches an unfinished download: from 1 to
    60 seconds, or 0 for not at all. The wait holds up the whole pre-check, and it
    only ever chooses a message."""
    return _from_1_or_off(text, refusal=_SECONDS_REFUSED, high=60, strip="s")


def _switch_text(value: bool) -> str:
    return "on" if value else "off"


def _number_text(value: float) -> str:
    return f"{value:g}"


#: The share of this machine's memory one render may use, in percent; 0
#: = no limit. Of the memory free when a model is handed out
#: (Config.model_limit).
RENDER_MEMORY_PERCENT = Setting(
    key="render_memory_percent",
    env="OMNICHEST_RENDER_MEMORY_PERCENT",
    parse=parse_percent,
    text=_number_text,
    default=DEFAULT_RENDER_MEMORY_PERCENT,
    off=0,
    off_typed=_PERCENT_REFUSED,
)
#: Whether a run hands its new models to the thumbnail backfill.
RENDER_AFTER_RUN = Setting(
    key="render_after_run", env="OMNICHEST_RENDER_AFTER_RUN", parse=parse_switch, text=_switch_text
)

#: How long the pre-check watches an unfinished download to see whether
#: it is still growing; 0 = not at all.
DOWNLOAD_PROBE_SECONDS = Setting(
    key="download_probe_seconds",
    env="OMNICHEST_DOWNLOAD_PROBE_SECONDS",
    parse=parse_seconds,
    text=_number_text,
    default=DEFAULT_DOWNLOAD_PROBE_SECONDS,
    off=0,
    off_typed=_SECONDS_REFUSED,
)

#: Whether a pack with both a video and a picture takes the video as its
#: cover. Page only: it has no variable.
PREFER_VIDEO_COVER = Setting(
    key="prefer_video_cover", env=None, parse=parse_switch, text=_switch_text, default=True
)

def parse_packs_at_once(text: str) -> int:
    """How many packs are read side by side: a whole number from 1, one
    after another, to 64."""
    try:
        value = int(str(text).strip())
    except ValueError:
        raise SettingRefused("Type a whole number from 1 to 64.") from None
    if not 1 <= value <= 64:
        raise SettingRefused("Type a whole number from 1 to 64.")
    return value


#: How many packs a walk of a library reads at once
#: (execution/read_ahead.py). Page only.
PACKS_AT_ONCE = Setting(key="packs_at_once", env=None, parse=parse_packs_at_once, text=str, default=16)


def parse_minutes(text: str) -> int:
    """A whole number of minutes, from 1 to a day."""
    try:
        value = int(str(text).strip())
    except ValueError:
        raise SettingRefused("Type a whole number from 1 to 1440.") from None
    if not 1 <= value <= 1440:
        raise SettingRefused("Type a whole number from 1 to 1440.")
    return value


#: How long a library that should be watched for changes may go unwatched
#: before the top bar's warnings name it. Page only.
WATCH_WARNING_MINUTES = Setting(
    key="watch_warning_minutes", env=None, parse=parse_minutes, text=str, default=10
)


def parse_copies(text: str) -> int:
    """How many database copies are kept: a whole number from 1 to 100.
    Never 0 - a backup removed as soon as it was written is no backup."""
    try:
        value = int(str(text).strip())
    except ValueError:
        raise SettingRefused("Type a whole number from 1 to 100.") from None
    if not 1 <= value <= 100:
        raise SettingRefused("Type a whole number from 1 to 100.")
    return value


#: How many copies of the database its backup folder keeps (Config.backup_path,
#: `backups/` beside it unless OMNICHEST_BACKUP_PATH names another), the
#: newest; older ones are removed. Page only.
DATABASE_COPIES_KEPT = Setting(key="database_copies_kept", env=None, parse=parse_copies, text=str, default=3)

#: How many of this tool's copies the external folder keeps
#: (Config.external_backup_folder), the newest; older ones are removed
#: after a copy is made there, and nothing else in it is touched. Page
#: only.
EXTERNAL_COPIES_KEPT = Setting(key="external_copies_kept", env=None, parse=parse_copies, text=str, default=7)


def parse_library_id(text: str) -> int:
    """A library, by its id. Which libraries may be chosen is
    library_folders.choose_default's to say: that needs the libraries."""
    try:
        value = int(str(text).strip())
    except ValueError:
        raise SettingRefused("Choose one of the libraries.") from None
    if value < 1:
        raise SettingRefused("Choose one of the libraries.")
    return value


#: The library a new pack goes to when its category does not say which.
#: Page only, and read through library_folders.default_folder: unsaved, it
#: is the library of OMNICHEST_STL_OUT_PATH's first path.
DEFAULT_LIBRARY = Setting(key="default_library", env=None, parse=parse_library_id, text=str)

#: The daily backup's hour when it is off: a number, not None, because a
#: saved None reads as nothing saved.
BACKUP_OFF = -1


def parse_backup_hour(text: str) -> int:
    """The hour of the daily copy on this server's clock, 0 to 23 - "4",
    "04" or "04:00" - or "off"."""
    word = str(text).strip().lower()
    # Not the switch's off words: "0" is midnight here.
    if word in ("off", "no", "false", "never"):
        return BACKUP_OFF
    match = re.fullmatch(r"(\d{1,2})(?::00)?", word)
    if match is None or not 0 <= int(match.group(1)) <= 23:
        raise SettingRefused("Type an hour from 0 to 23, such as 4 or 04:00.")
    return int(match.group(1))


def backup_hour_text(hour: int) -> str:
    return "off" if hour == BACKUP_OFF else f"{hour:02d}:00"


#: When the daily copy of the database is made: at an hour the admin
#: sets, 04:00 by default. Page only.
DATABASE_BACKUP_HOUR = Setting(
    key="database_backup_hour",
    env=None,
    parse=parse_backup_hour,
    text=backup_hour_text,
    default=4,
    off=BACKUP_OFF,
)
#: Whether the daily copy holds the pictures too. Off by default: a copy
#: with them is the whole of thumbnails.db again, every day.
DAILY_COPY_PICTURES = Setting(
    key="daily_copy_pictures", env=None, parse=parse_switch, text=_switch_text, default=False
)
#: Whether the daily job also makes a copy in the external folder, right
#: after the copy here. On by default; nothing where no folder is set.
EXTERNAL_DAILY = Setting(key="external_daily", env=None, parse=parse_switch, text=_switch_text, default=True)
#: Whether that copy holds the pictures too: a choice of its own, since
#: the share may have the room the server's disk does not. On by
#: default.
EXTERNAL_DAILY_PICTURES = Setting(
    key="external_daily_pictures", env=None, parse=parse_switch, text=_switch_text, default=True
)


def parse_spoolman_url(text: str) -> str:
    """The household's Spoolman, as spoolman.normalize_url keeps it; empty
    is none, which a saved value may say over the variable's."""
    try:
        return spoolman.normalize_url(str(text))
    except ValueError as exc:
        raise SettingRefused(str(exc)) from None


#: The household's Spoolman, which the Filament Manager reads. The page wins
#: over OMNICHEST_SPOOLMAN_URL, as for every setting here. Read where it is
#: used, so a new address applies at once.
SPOOLMAN_URL = Setting(key="spoolman_url", env="OMNICHEST_SPOOLMAN_URL", parse=parse_spoolman_url, text=str)


def parse_technologies(text: str) -> tuple[str, ...]:
    """The technologies ticked: their keys, separated by commas as the table
    keeps them and as the page's ticks are joined. At least one, since a
    printer needs a technology."""
    words = {word.strip().lower() for word in str(text).split(",") if word.strip()}
    if not words <= set(library_db.PRINTER_TYPES):
        raise SettingRefused("Choose from the technologies listed.")
    if not words:
        raise SettingRefused("Keep at least one checked: a printer needs a technology.")
    return tuple(kind for kind in library_db.PRINTER_TYPES if kind in words)


#: The technologies a printer's Technology box offers: FDM and Resin until
#: an admin ticks more. Unticking one only stops offering it: the printers
#: that have it keep it. Page only.
PRINTER_TECHNOLOGIES = Setting(
    key="printer_technologies", env=None, parse=parse_technologies, text=",".join, default=("fdm", "resin")
)


def parse_folders(text: str) -> tuple[Path, ...]:
    """Folders, one a line, each a whole path inside the container, the
    same one twice kept once. None at all is a value of its own: no print
    folder, so the libraries' print files are read."""
    folders = []
    for line in str(text).splitlines():
        typed = line.strip()
        if not typed:
            continue
        if not typed.startswith("/"):
            raise SettingRefused(f"{typed} is not a path inside the container: it starts with /")
        folders.append(Path(os.path.normpath(typed)))
    return tuple(dict.fromkeys(folders))


def folders_text(folders: tuple[Path, ...]) -> str:
    return "\n".join(str(folder) for folder in folders)


#: The folders the print files are read from: a list on Admin -> Settings,
#: in its Printers section, which wins over OMNICHEST_PRINT_ARCHIVE_PATHS
#: as every setting here does. None means the libraries' print files.
#: Changed only by its own Add and Remove (webui/routes_print_folders.py),
#: since a change can take prints off the Prints page, and that is said
#: first. Read where it is used, through print_folders.
PRINT_FOLDERS = Setting(
    key="print_archive_paths", env="OMNICHEST_PRINT_ARCHIVE_PATHS", parse=parse_folders, text=folders_text, default=()
)


def parse_difference(text: str) -> float:
    """A colour difference, as colour_difference.py measures one: 0 (the
    same colour) to 100 (black against white)."""
    return _number(text, refusal="Type a number from 0 to 100, such as 2 or 2.5.", low=0, high=100)


def _same_below_close(conn: sqlite3.Connection, value: float) -> None:
    close = saved_or_default(conn, COLOUR_CLOSE)
    if value >= close:
        raise SettingRefused(f"Same must be lower than Close ({_number_text(close)}).")


def _close_above_same(conn: sqlite3.Connection, value: float) -> None:
    """A Close not above Same would never offer anything."""
    same = saved_or_default(conn, COLOUR_SAME)
    if value <= same:
        raise SettingRefused(f"Close must be higher than Same ({_number_text(same)}).")


#: How far apart a filament's colour and a project's may look and still be
#: the same colour, and close. Page only.
COLOUR_SAME = Setting(
    key="colour_same_within", env=None, parse=parse_difference, text=_number_text, default=2.0, check=_same_below_close
)
COLOUR_CLOSE = Setting(
    key="colour_close_within",
    env=None,
    parse=parse_difference,
    text=_number_text,
    default=10.0,
    check=_close_above_same,
)


def material_key(name: str) -> str:
    """A material's name as it is compared: case and spaces aside, so
    "PLA+", "pla +" and "PLA +" are one."""
    return "".join(name.split()).casefold()


def parse_material_lines(text: str) -> tuple[tuple[str, ...], ...]:
    """The materials that count as the same: one group a line, its names
    separated by commas, as the page's box holds them. Blank lines and
    names are left out. A material on two lines is refused, since it
    would then count as the same as both."""
    lines = []
    seen: dict[str, int] = {}
    for number, line in enumerate(str(text).splitlines(), start=1):
        names = tuple(name.strip() for name in line.split(",") if name.strip())
        if not names:
            continue
        for name in names:
            key = material_key(name)
            if key in seen and seen[key] != number:
                raise SettingRefused(f"{name} is on two lines. Keep it on one.")
            seen[key] = number
        lines.append(names)
    return tuple(lines)


def material_lines_text(lines: tuple[tuple[str, ...], ...]) -> str:
    return "\n".join(", ".join(names) for names in lines)


#: Materials a print's colours printed together may be matched across (one
#: group a line). Page only.
MATERIALS_ALIKE = Setting(
    key="materials_alike",
    env=None,
    parse=parse_material_lines,
    text=material_lines_text,
    default=(("PLA", "PLA+", "Silk"), ("PETG", "PET"), ("TPU", "FLEX")),
)

#: What adding a library with one press does by itself: read through
#: new_libraries.choices as a library is added. The starting values are the
#: setup wizard's. Page only.
NEW_LIBRARY_THUMBNAILS = Setting(
    key="new_library_thumbnails", env=None, parse=parse_switch, text=_switch_text, default=True
)
NEW_LIBRARY_RENAME = Setting(
    key="new_library_rename", env=None, parse=parse_switch, text=_switch_text, default=False
)
NEW_LIBRARY_MONITORED = Setting(
    key="new_library_monitored", env=None, parse=parse_switch, text=_switch_text, default=True
)


def parse_name_rules(text: str) -> tuple[NameRule, ...]:
    """The naming rules checked, separated by commas; none is a choice."""
    words = {word.strip() for word in str(text).split(",") if word.strip()}
    if not words <= {rule.value for rule in NameRule}:
        raise SettingRefused("Choose from the rules listed.")
    return tuple(rule for rule in NameRule if rule.value in words)


NEW_LIBRARY_RULES = Setting(
    key="new_library_rules",
    env=None,
    parse=parse_name_rules,
    text=lambda rules: ",".join(rule.value for rule in rules),
    default=tuple(NameRule),
)


#: The clean-up steps, in the order they are taken (webui/cleanup.py's
#: STEPS, which a test holds to these).
CLEANUP_STEPS = (
    "archives", "extensions", "junk", "macos", "compaction", "duplicates", "pairs", "windows_names"
)


def parse_cleanup_steps(text: str) -> tuple[str, ...]:
    """The clean-up steps checked, separated by commas; none is a choice."""
    words = {word.strip() for word in str(text).split(",") if word.strip()}
    if not words <= set(CLEANUP_STEPS):
        raise SettingRefused("Choose from the steps listed.")
    return tuple(step for step in CLEANUP_STEPS if step in words)


#: The steps adding a library takes by itself. Every step is off at
#: first, since most of them delete.
NEW_LIBRARY_CLEANUP = Setting(
    key="new_library_cleanup",
    env=None,
    parse=parse_cleanup_steps,
    text=",".join,
    default=(),
)


#: What the Junk step does with a pack that holds no model
#: (junk.Modelless' values, which a test holds to these).
MODELLESS_CHOICES = ("review", "delete", "keep")


def parse_modelless(text: str) -> str:
    if str(text).strip() not in MODELLESS_CHOICES:
        raise SettingRefused("Choose from the list.")
    return str(text).strip()


#: The same for a library being added (only listed, unless chosen
#: otherwise). Used while its Junk step is.
NEW_LIBRARY_MODELLESS = Setting(
    key="new_library_modelless", env=None, parse=parse_modelless, text=str, default="review"
)


SETTINGS = (
    RENDER_MEMORY_PERCENT,
    RENDER_AFTER_RUN,
    DOWNLOAD_PROBE_SECONDS,
    PREFER_VIDEO_COVER,
    PACKS_AT_ONCE,
    DEFAULT_LIBRARY,
    DATABASE_COPIES_KEPT,
    EXTERNAL_COPIES_KEPT,
    DATABASE_BACKUP_HOUR,
    DAILY_COPY_PICTURES,
    EXTERNAL_DAILY,
    EXTERNAL_DAILY_PICTURES,
    SPOOLMAN_URL,
    PRINTER_TECHNOLOGIES,
    PRINT_FOLDERS,
    COLOUR_SAME,
    COLOUR_CLOSE,
    MATERIALS_ALIKE,
    NEW_LIBRARY_THUMBNAILS,
    NEW_LIBRARY_RENAME,
    NEW_LIBRARY_RULES,
    NEW_LIBRARY_MONITORED,
)


def _saved_value(setting: Setting, row: sqlite3.Row | None) -> Any:
    """The value a saved row holds, or None when there is none - or when
    it holds something the page would not have saved (a hand-edited
    row), in which case the starting value stands."""
    if row is None:
        return None
    try:
        return setting.parse(row["value"])
    except SettingRefused:
        return None


def current(setting: Setting, config: Config, conn: sqlite3.Connection) -> Current:
    if setting.env is None:
        starting, source = setting.default, SOURCE_DEFAULT
    else:
        starting = getattr(config, setting.key)
        source = SOURCE_ENVIRONMENT if os.environ.get(setting.env) else SOURCE_DEFAULT
    row = library_db.get_setting(conn, setting.key)
    saved = _saved_value(setting, row)
    if saved is None:
        return Current(value=starting, source=source, starting=starting)
    return Current(value=saved, source=SOURCE_SAVED, starting=starting)


def _when_on_key(setting: Setting) -> str:
    return f"{setting.key}_when_on"


def value_when_on(setting: Setting, config: Config, conn: sqlite3.Connection) -> Any:
    """The value of a setting that can be turned off, as ticking its box
    would have it: the one in force, or, while it is off, the one it had
    before, else the starting one, else the default."""
    now = current(setting, config, conn)
    kept = _saved_value(setting, library_db.get_setting(conn, _when_on_key(setting)))
    return next(value for value in (now.value, kept, now.starting, setting.default) if value not in (None, setting.off))


def apply(config: Config, conn: sqlite3.Connection) -> Config:
    """`config` with every saved setting in force. Unchanged when
    nothing is saved - so a Config built by hand, as every test builds
    one, keeps exactly the values it was given."""
    rows = library_db.saved_settings(conn)
    changes: dict[str, Any] = {}
    for setting in SETTINGS:
        if setting.env is None:
            continue  # page only, so not in Config: saved_or_default reads it
        saved = _saved_value(setting, rows.get(setting.key))
        if saved is not None:
            changes[setting.key] = saved
    # A Config from the environment measures the limit when it is asked
    # (Config.model_limit); one built by hand has its limit fixed.
    if RENDER_MEMORY_PERCENT.key in changes and not config.measure_memory:
        changes["max_model_bytes"] = max_model_bytes_for(changes[RENDER_MEMORY_PERCENT.key])
    return dataclasses.replace(config, **changes) if changes else config


def saved_or_default(conn: sqlite3.Connection, setting: Setting) -> Any:
    """A page-only setting's value in force."""
    saved = _saved_value(setting, library_db.get_setting(conn, setting.key))
    return setting.default if saved is None else saved


def applied(config: Config) -> Config:
    """apply() for a caller with no connection of its own - a job running
    after the request that started it has gone. A library with no
    database yet has nothing saved."""
    if not library_db.db_path(config.database_path).exists():
        return config
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        return apply(config, conn)
    finally:
        conn.close()


def save(
    conn: sqlite3.Connection, setting: Setting, text: str, *, user_id: int | None, box_on: bool = False
) -> Any:
    """Save what was typed, or refuse it (SettingRefused) and save
    nothing. Returns the value saved. `box_on` is a setting's check box
    posted as on, with which `off` may be refused (Setting.off_typed)."""
    value = setting.parse(text)
    if box_on and setting.off_typed and value == setting.off:
        raise SettingRefused(setting.off_typed)
    if setting.check is not None:
        setting.check(conn, value)
    if setting.off is not None and value == setting.off:
        before = _saved_value(setting, library_db.get_setting(conn, setting.key))
        if before not in (None, setting.off):
            library_db.set_setting(conn, _when_on_key(setting), setting.text(before), user_id=user_id)
    library_db.set_setting(conn, setting.key, setting.text(value), user_id=user_id)
    return value
