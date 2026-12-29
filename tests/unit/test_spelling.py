"""What a person reads is in American English (docs/developer-notes.md, "How texts are
written"): the pages, the messages and the current documents. Names in the code and the
database keep the spelling they have, and so do a quotation and a record."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "omnichest3d"
DOCUMENTS = """
README.md
architecture.md
docs/developer-notes.md
docs/third-party.md
""".split()
DOCUMENTS += sorted(str(path.relative_to(ROOT)) for path in (ROOT / "docs" / "architecture").glob("*.md"))

_BRITISH = re.compile(
    r"(?<![\w./#$@`-])("
    r"(?:un|multi)?colour\w*|grey\w*|(?:un)?favour\w*|behaviour\w*|neighbour\w*|honour\w*|flavour\w*|harbour\w*"
    r"|(?:un)?recognis\w+|organis\w+|normalis\w+|optimis\w+|initialis(?!m)\w+|finalis\w+|minimis\w+|maximis\w+"
    r"|categoris\w+|customis\w+|serialis\w+|materialis\w+|summaris\w+|rasteris\w+|synchronis\w+|analys(?:e|ed|ing)"
    r"|centre[sd]?|(?:milli|centi|kilo)?metres?|(?:milli)?litres?|cancell(?:ed|ing)|(?:un)?labell(?:ed|ing)"
    r"|licences?|defence|judgement\w*|catalogues?|maths|whilst|amongst|towards|afterwards|straight away"
    r"|(?:un)?tick(?:s|ed|ing)?|tick box(?:es)?"
    r")(?![\w`(=/]|-[a-z])",
    re.IGNORECASE,
)


def british(text: str) -> list[str]:
    return [m.group(0) for m in _BRITISH.finditer(text)]


def _page_text(source: str) -> str:
    """A template's words: no comment, script, tag or expression, but the
    attributes a person reads or hears."""
    source = re.sub(r"\{#.*?#\}|<!--.*?-->|<script\b.*?</script>", " ", source, flags=re.S)
    source = re.sub(r"\{%.*?%\}|\{\{.*?\}\}", " ", source, flags=re.S)
    said = re.findall(r'\b(?:title|aria-label|placeholder|alt|data-fetch-modal)="([^"]*)"', source)
    return "\n".join([re.sub(r"<[^>]*>", " ", source), *said])


def _messages(path: Path) -> list[tuple[int, str]]:
    """A module's strings that read as text: a sentence, or a word with a
    capital, and neither a docstring nor SQL."""
    tree = ast.parse(path.read_text())
    docstrings = {
        id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }
    return [
        (node.lineno, node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings
        and (" " in node.value.strip() or node.value[:1].isupper())
        and not re.search(r"SELECT|INSERT|CREATE|UPDATE|DELETE FROM|CHECK \(|<[a-z]+ ", node.value)
    ]


def _prose(document: str) -> str:
    """A document without its code, its links' targets and its quotations."""
    return re.sub(
        r"```.*?```|``[^`]+``|`[^`]+`|\]\([^)]*\)|https?://\S+|\*[\"“](?:[^*]|\*\*)*?[\"”]\*", " ", document, flags=re.S
    )


@pytest.mark.parametrize("text", ["The colours", "greyed out", "Untick all", "not recognised", "Cancelled"])
def test_a_british_word_is_found(text):
    assert british(text)


@pytest.mark.parametrize("text", ["`colour_close_within`", "chart-colour", "sticker"])
def test_a_name_is_not(text):
    assert not british(text)


def test_the_pages_are_in_american_english():
    found = {
        str(path.relative_to(PACKAGE)): words
        for path in sorted((PACKAGE / "webui" / "templates").rglob("*.html"))
        if (words := british(_page_text(path.read_text())))
    }
    assert not found


def test_the_messages_are_in_american_english():
    # schema.py's are its tables, spoolman.py's Spoolman's own names.
    found = [
        f"{path.relative_to(PACKAGE)}:{line}: {words}"
        for path in sorted(PACKAGE.rglob("*.py"))
        if path.name not in ("schema.py", "spoolman.py")
        for line, text in _messages(path)
        if (words := british(text))
    ]
    assert not found, "\n".join(found)


@pytest.mark.parametrize("name", DOCUMENTS)
def test_the_current_documents_are_in_american_english(name):
    assert british(_prose((ROOT / name).read_text())) == []
