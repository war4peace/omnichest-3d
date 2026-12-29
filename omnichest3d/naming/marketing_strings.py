"""Known-strings database for stripping creator handles/watermarks from
destination names (naming rule 3; architecture.md, "Naming").

Loaded from a seed JSON file checked into the repo, optionally overridden
by a user-editable file in the appdata/config path. Carries a version
number from day one: every strip should be attributable to the DB version
that performed it, so a later "reprocess already-processed content when
the database grows" maintenance action (described but not built yet) has
something to key off.

Two match types: "substring" (an exact literal, e.g. the Telegram-handle
style "t.me_MOXOMOR_aka" with no "@" at all) and "at_prefix_token" (a
generic rule: strip any "@" plus the run of word characters immediately
following it, wherever it appears in the name - front, middle, or end).
The rule originally rejected a one-shot "@\\S+$" regex as
"too broad ... for a single pattern to safely generalize" - real
accumulated data since then showed every "@..." token encountered really
is a creator handle/watermark, never part of a genuine title, and the
earlier regex's real flaw was being anchored to end-of-string only (real
handles show up at the front and in the middle too, e.g. "@Paper_3D_STL
Lilith Dahlia"). "at_prefix_token" isn't a bypass of the known-strings-
database approach that rejection preferred - it's expressed *as* an entry
in that same database (still versioned, still overridable/removable by
editing marketing_strings.json), just a generic rule instead of a literal
one, sitting alongside literal entries for the handle styles (like the
Telegram one) that don't use "@" at all.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

_AT_PREFIX_TOKEN_RE = re.compile(r"@\w+")


@dataclass(frozen=True)
class MarketingStringEntry:
    pattern: str
    match: str  # "substring" | "at_prefix_token"
    case_sensitive: bool = False


@dataclass(frozen=True)
class MarketingStringDB:
    version: int
    entries: tuple[MarketingStringEntry, ...]

    def strip(self, name: str, *, replacement: str = "") -> tuple[str, list[str]]:
        """Returns (name with matching strings removed, list of the
        actual substrings that matched — for "at_prefix_token" this is
        each literal "@token" found, not the abstract rule). Whitespace
        left behind by a removed substring is not collapsed here: each
        match is replaced by `replacement`, which naming.pack_key sets to
        a mark it then closes into one separator (sanitize.py's
        `_close_removals`).
        """
        result = name
        matched: list[str] = []
        for entry in self.entries:
            if entry.match == "at_prefix_token":
                found = _AT_PREFIX_TOKEN_RE.findall(result)
                if found:
                    matched.extend(found)
                    result = _AT_PREFIX_TOKEN_RE.sub(replacement, result)
                continue
            if entry.match != "substring":
                continue
            haystack = result if entry.case_sensitive else result.lower()
            needle = entry.pattern if entry.case_sensitive else entry.pattern.lower()
            if needle in haystack:
                matched.append(entry.pattern)
                if entry.case_sensitive:
                    result = result.replace(entry.pattern, replacement)
                else:
                    idx = haystack.find(needle)
                    while idx != -1:
                        result = result[:idx] + replacement + result[idx + len(needle):]
                        haystack = result.lower()
                        idx = haystack.find(needle)
        return result, matched


def _parse(data: dict) -> MarketingStringDB:
    entries = tuple(
        MarketingStringEntry(
            pattern=e["pattern"],
            match=e.get("match", "substring"),
            case_sensitive=e.get("case_sensitive", False),
        )
        for e in data.get("entries", [])
    )
    return MarketingStringDB(version=data.get("version", 0), entries=entries)


def load_default() -> MarketingStringDB:
    raw = resources.files("omnichest3d.naming.data").joinpath("marketing_strings.default.json").read_text()
    return _parse(json.loads(raw))


def load_with_override(config_path: Path) -> MarketingStringDB:
    """Loads config_path/marketing_strings.json if present, otherwise the
    checked-in default.
    """
    override = config_path / "marketing_strings.json"
    if override.is_file():
        return _parse(json.loads(override.read_text()))
    return load_default()
