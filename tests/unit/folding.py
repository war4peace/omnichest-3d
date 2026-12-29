"""What a check page draws folded: its findings, each a `<details
class="fold-section">` with an id, drawn folded, and what is no finding
outside them, in sight."""

from __future__ import annotations

import re

_SECTION = re.compile(r'<details class="fold-section[^"]*" id="([^"]+)"( open)?(?: data-fold-follows)?>')


def sections(html: str) -> dict[str, bool]:
    """Each folding section, by id, and whether it is drawn open."""
    return {m[0]: bool(m[1]) for m in _SECTION.findall(html)}


def outside(html: str) -> str:
    """The page without its folding sections, its whitespace collapsed."""
    return " ".join(re.sub(r'<details class="fold-section.*?</details>', "", html, flags=re.S).split())
