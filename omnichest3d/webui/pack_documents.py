"""A pack's documents, as its page's Documents tab lists them and as a browser
shows one (architecture.md, "Documents").

A document has no id of its own: the content index names it by its path, and
Read again writes the index anew. So its address holds a `key`, taken from its
path. The path itself never comes from the browser, and the key stays the same
as long as the file keeps its place.
"""

from __future__ import annotations

import codecs
import hashlib
import posixpath
import re
import sqlite3
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote, urlsplit

from markdown_it import MarkdownIt
from markdown_it.token import Token
from markupsafe import Markup

from omnichest3d import library_db
from omnichest3d.report.render import format_size_short

#: The Documents tab in the pack page's address; the Models tab has no name.
TAB = "documents"

#: Rows in one chunk of the list, as many as of the models.
PAGE_SIZE = 200

#: The most documents one ZIP of a selection holds, as of models.
MAX_ZIP = 200

#: The most of a text that is shown. A longer one is a listing or a log, and a
#: browser takes long to draw it: Download has the whole file.
MAX_SHOWN = 1024 * 1024

TOO_LONG = "This document is too long to be shown here. Download the file to read it."
NOT_TEXT = "This file does not contain text, whatever its name says. Download the file to look into it."
EMPTY = "This document is empty."


@dataclass(frozen=True)
class Document:
    """One row of the list."""

    pack_id: int
    #: From the pack's folder, as every path on the pack page.
    path: str
    size_bytes: int

    @property
    def key(self) -> str:
        return hashlib.sha256(self.path.encode("utf-8", "surrogateescape")).hexdigest()[:16]

    @property
    def name(self) -> str:
        return PurePosixPath(self.path).name

    @property
    def kind(self) -> str:
        return PurePosixPath(self.path).suffix[1:].upper()

    @property
    def size(self) -> str:
        return format_size_short(self.size_bytes)

    @property
    def is_pdf(self) -> bool:
        """A PDF is shown by the browser, in a tab of its own; the others in a
        pop-up over the list."""
        return self.kind == "PDF"

    @property
    def _address(self) -> str:
        return f"/packs/{self.pack_id}/documents/{self.key}"

    @property
    def view_url(self) -> str:
        """Ends in the file's name, which a browser puts on the tab of a PDF."""
        return f"{self._address}/view/{quote(self.name, safe='', errors='surrogateescape')}"

    @property
    def download_url(self) -> str:
        return f"{self._address}/download"

    def picture_url(self, number: int) -> str:
        return f"{self._address}/picture/{number}"


def listed(pack_id: int, rows: Iterable[sqlite3.Row]) -> list[Document]:
    return [Document(pack_id, row["relative_path"], row["size_bytes"]) for row in rows]


def with_keys(conn: sqlite3.Connection, pack_id: int, keys: Collection[str]) -> list[Document]:
    """The pack's documents that have these keys, in the list's order. A key of
    a file that was moved or deleted since names none."""
    return [each for each in listed(pack_id, library_db.list_documents(conn, pack_id)) if each.key in keys]


@dataclass(frozen=True)
class Shown:
    """What the pop-up holds: a text, a Markdown file drawn, or why neither."""

    text: str = ""
    drawn: Markup | None = None
    problem: str = ""


def shown(conn: sqlite3.Connection, document: Document, path: Path) -> Shown:
    """The document's text. `path` is a file known to be readable."""
    text, problem = read_text(path)
    if problem:
        return Shown(problem=problem)
    if document.kind != "MD":
        return Shown(text=text)
    sources = picture_sources(text)

    def picture_at(source: str) -> str | None:
        return document.picture_url(sources.index(source)) if picture_path(conn, document, source) else None

    return Shown(drawn=drawn(text, picture_at))


def read_text(path: Path) -> tuple[str, str]:
    """The text of a file, or why none is shown."""
    with path.open("rb") as file:
        data = file.read(MAX_SHOWN + 1)
    if len(data) > MAX_SHOWN:
        return "", TOO_LONG
    text = decoded(data)
    if text is None:
        return "", NOT_TEXT
    return text, "" if text.strip() else EMPTY


def decoded(data: bytes) -> str | None:
    """The text of a file that does not say how it is written: as its first
    bytes mark it, else UTF-8, else the Windows code page of western Europe,
    which nearly all the rest of such files in real libraries are in. None for
    a file that holds no text."""
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text = data.decode("utf-16", errors="replace")
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("cp1252", errors="replace")
    if "\0" in text:
        return None
    return text.replace("\r\n", "\n").replace("\r", "\n")


# --- Markdown ---------------------------------------------------------------------

# HTML in a file is shown as the text it is: a stranger wrote the file.
_markdown = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])

#: The pictures of a pack that a document shows, with their types. No SVG,
#: which can hold a script.
PICTURE_TYPES = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif",
    ".webp": "image/webp", ".bmp": "image/bmp",
}

#: What a text holds that Markdown itself does not know, and that people write
#: all the same: a web address on its own, and a line break in HTML.
_IN_TEXT = re.compile(r"(https?://[^\s<>\"]+)|<br\s*/?>", re.IGNORECASE)

_TASKS = {"[ ] ": "\u2610 ", "[x] ": "\u2611 ", "[X] ": "\u2611 "}


def drawn(text: str, picture_at: Callable[[str], str | None] = lambda _source: None) -> Markup:
    """A Markdown file as HTML. `picture_at` gives the address of a picture, by
    what the file says of its place, or None for one that is not in the pack:
    that one becomes a link, since showing it would ask a server on the
    internet. Another link stays one only where it leads to a website: a path to
    a file of the pack is no address here."""
    tokens = _markdown.parse(text)
    for before, token in zip([None, None, *tokens], tokens, strict=False):
        if token.type == "inline":
            token.children = list(_drawn_line(token.children or [], picture_at))
            if before is not None and before.type == "list_item_open" and token.children:
                first = token.children[0]
                if first.type == "text" and first.content[:4] in _TASKS:
                    first.content = _TASKS[first.content[:4]] + first.content[4:]
    return Markup(_markdown.renderer.render(tokens, _markdown.options, {}))  # noqa: S704 - no HTML of the file's


def _drawn_line(tokens: list[Token], picture_at: Callable[[str], str | None]) -> Iterable[Token]:
    # The links around the token: True for each one that stays.
    around: list[bool] = []
    for token in tokens:
        if token.type == "link_open":
            around.append(_leads_out(str(token.attrGet("href"))))
            if around[-1]:
                yield _opening(str(token.attrGet("href")))
        elif token.type == "link_close":
            if around.pop():
                yield token
        elif token.type == "image":
            source, said = str(token.attrGet("src")), f"Picture: {token.content}" if token.content else "Picture"
            address = picture_at(source)
            if address is not None:
                token.attrSet("src", address)
                token.attrSet("loading", "lazy")
                yield token
            elif _leads_out(source) and not any(around):
                yield from _link(source, said)
            else:
                yield _text(said)
        elif token.type == "text" and not any(around):
            yield from _links_and_breaks(token.content)
        else:
            yield token


def _links_and_breaks(content: str) -> Iterable[Token]:
    at = 0
    for found in _IN_TEXT.finditer(content):
        yield _text(content[at : found.start()])
        at = found.end()
        if found[1] is None:
            yield Token("hardbreak", "br", 0)
            continue
        # The full stop after an address belongs to the sentence, and so does a
        # bracket that opened before the address.
        address = found[1].rstrip(".,;:!?'*")
        if address.endswith(")") and "(" not in address:
            address = address.rstrip(").,;:!?'*")
        at = found.start() + len(address)
        yield from _link(address, address)
    yield _text(content[at:])


def _leads_out(address: str) -> bool:
    return urlsplit(address).scheme in ("http", "https", "mailto")


def _opening(address: str) -> Token:
    return Token("link_open", "a", 1, attrs={"href": address, "target": "_blank", "rel": "noopener noreferrer"})


def _link(address: str, said: str) -> Iterable[Token]:
    yield from (_opening(address), _text(said), Token("link_close", "a", -1))


def _text(content: str) -> Token:
    return Token("text", "", 0, content=content)


# --- the pictures of a Markdown file ----------------------------------------------


def picture_sources(text: str) -> list[str]:
    """Where the file says its pictures are, in the file's order: a picture's
    address in the tool is its number in this list."""
    lines = (token.children or [] for token in _markdown.parse(text) if token.type == "inline")
    return [str(token.attrGet("src")) for line in lines for token in line if token.type == "image"]


def picture_path(conn: sqlite3.Connection, document: Document, source: str) -> str | None:
    """The path in the pack of a picture that the document names from its own
    folder, or None for what is no picture of the pack."""
    asked = urlsplit(source)
    if asked.scheme or asked.netloc or not asked.path or asked.path.startswith("/"):
        return None
    path = posixpath.normpath(posixpath.join(posixpath.dirname(document.path), unquote(asked.path).replace("\\", "/")))
    if PurePosixPath(path).suffix.lower() not in PICTURE_TYPES:
        return None
    return path if library_db.holds_file(conn, document.pack_id, path) else None
