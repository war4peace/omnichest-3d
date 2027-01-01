"""The manual as the pages of Help (webui/routes_help.py).

Help shows the manual itself, `docs/manual`, so there is one text, and it is
the text of the version that runs. A checkout reads its own `docs/manual`; the
image has no `docs` folder, and its build copies the manual into the package
(Dockerfile).

A page's Markdown becomes HTML once, and again when a file of the manual has
changed, so a changed text needs no restart. Headings get the anchors GitHub
gives them, which the manual's own links use. HTML in a page would be shown as
text and not taken over: the manual has none.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from html import escape
from pathlib import Path

from markdown_it import MarkdownIt
from markdown_it.token import Token
from markupsafe import Markup
from PIL import Image

_IN_A_CHECKOUT = Path(__file__).parents[2] / "docs" / "manual"
_IN_THE_PACKAGE = Path(__file__).parent / "manual_pages"

#: Where a file beside the manual is for a reader of Help: the manual names a
#: few, such as the license.
_PUBLIC_FILES = "https://github.com/war4peace/omnichest-3d/blob/main/"
_CONTENTS = "README"

#: The page of the manual that fits a page of the tool, by the tool's address;
#: the first that matches. Any other address gets the contents.
_FITTING: tuple[tuple[str, str], ...] = (
    (r"/login", "troubleshooting#signing-in"),
    (r"/restore(/.*)?", "backups#restore-a-backup-on-a-new-installation"),
    (r"/setup/library", "first-setup#add-your-first-library"),
    (r"/setup(/.*)?", "first-setup"),
    (r"/packs/selection", "finding-packs#act-on-several-packs"),
    (r"/packs/\d+/models/.*", "pack-page#look-at-a-model"),
    (r"/packs/\d+/documents/.*", "pack-page#read-the-documents"),
    (r"/packs/\d+/sliced/.*", "pack-page#open-or-download-the-sliced-files"),
    (r"/packs/\d+/move-folders", "organizing#split-a-pack"),
    (r"/packs/\d+/rename", "organizing#rename-a-pack"),
    (r"/packs/\d+/cover/.*", "pack-page#choose-a-cover"),
    (r"/packs/\d+(/.*)?", "pack-page"),
    (r"/packs", "finding-packs"),
    (r"/tags(/.*)?", "organizing#rename-merge-and-delete-tags"),
    (r"/prints(/.*)?", "prints"),
    (r"/filaments(/.*)?", "filaments"),
    (r"/printers(/.*)?", "printers"),
    (r"/computers(/.*)?", "slicer"),
    (r"/account", "accounts"),
    (r"/admin/import(/.*)?", "importing"),
    (r"/admin/libraries/add(/.*)?", "libraries#add-a-library"),
    (r"/admin/libraries/\d+/cleanup(/.*)?", "cleaning-up"),
    (r"/admin/libraries/\d+/names(/.*)?", "organizing#tidy-many-names-at-once"),
    (r"/admin/libraries/\d+/gone(/.*)?", "libraries#packs-that-are-missing"),
    (r"/admin/libraries(/.*)?", "libraries"),
    (r"/admin/folders(/.*)?", "prints#say-where-your-sliced-files-are"),
    (r"/admin/categories(/.*)?", "organizing#rename-merge-or-move-categories"),
    (r"/admin/packs/library", "organizing#move-packs-to-another-library"),
    (r"/admin/packs/moves/.*", "organizing#while-packs-move"),
    (r"/admin/packs(/.*)?", "organizing#change-several-packs-at-once"),
    (r"/admin/database(/.*)?", "backups"),
    (r"/admin/after-restore", "backups#after-the-restore"),
    (r"/admin/settings(/.*)?", "settings"),
    (r"/admin/users(/.*)?", "accounts"),
    (r"/admin/thumbnails(/.*)?", "troubleshooting#thumbnails-and-the-3d-view"),
    (r"/admin/logs", "troubleshooting"),
)

#: Characters of a section's text around the first word found.
_BEFORE, _AROUND = 60, 220


@dataclass(frozen=True)
class Section:
    """A heading with the text under it, up to the next heading."""

    page: str
    page_title: str
    #: None for what stands above a page's first section.
    slug: str | None
    title: str
    text: str
    level: int

    @property
    def address(self) -> str:
        return _address(self.page, self.slug)


@dataclass(frozen=True)
class Page:
    key: str
    title: str
    html: Markup
    sections: tuple[Section, ...]

    @property
    def address(self) -> str:
        return _address(self.key)

    @property
    def listed(self) -> list[Section]:
        """The sections the list beside the page shows under its name."""
        return [section for section in self.sections if section.level == 2]


@dataclass(frozen=True)
class Manual:
    #: By key, the file's name without its ending; the contents among them.
    pages: dict[str, Page]
    #: The other pages, in the order and the groups of the contents' table.
    groups: tuple[tuple[str, tuple[Page, ...]], ...]

    @property
    def contents(self) -> Page:
        return self.pages[_CONTENTS]


@dataclass(frozen=True)
class Found:
    """A section that holds every word looked for."""

    section: Section
    #: Its text around the first of them, with the words marked.
    excerpt: Markup


def folder() -> Path:
    return _IN_A_CHECKOUT if _IN_A_CHECKOUT.is_dir() else _IN_THE_PACKAGE


def picture(name: str) -> Path | None:
    """A picture of the manual, by a name that a page gives it."""
    return next((path for path in (folder() / "pictures").iterdir() if path.name == name), None)


def address_for(path: str) -> str:
    """The address in Help that fits a page of the tool, `path`."""
    for pattern, target in _FITTING:
        if re.fullmatch(pattern, path):
            page, _, slug = target.partition("#")
            return _address(page, slug or None)
    return _address(_CONTENTS)


_read: tuple[tuple, Manual] | None = None


def manual() -> Manual:
    """The manual as it is on disk now."""
    global _read
    paths = sorted(folder().glob("*.md"))
    seen = tuple((path.name, (st := path.stat()).st_mtime_ns, st.st_size) for path in paths)
    kept = _read
    if kept is None or kept[0] != seen:
        kept = (seen, _read_all(paths))
        _read = kept
    return kept[1]


def search(words: str) -> list[Found]:
    """The sections that hold every word, the best first: a word in a heading
    counts more than one in the text, and the page's own name in between."""
    wanted = list(dict.fromkeys(words.casefold().split()))
    if not wanted:
        return []
    found = []
    for page in _in_order(manual()):
        for section in page.sections:
            title, page_title, text = (part.casefold() for part in (section.title, section.page_title, section.text))
            scores = [4 * (word in title) + 2 * (word in page_title) + (word in text) for word in wanted]
            # A page's name alone finds the page, and not each of its sections.
            if all(scores) and (section.slug is None or any(word in title or word in text for word in wanted)):
                found.append((-sum(scores), Found(section, _excerpt(section.text, wanted))))
    return [each for _, each in sorted(found, key=lambda pair: pair[0])]


def _in_order(read: Manual) -> Iterator[Page]:
    for _, pages in read.groups:
        yield from pages


def _address(page: str, slug: str | None = None) -> str:
    return ("/help" if page == _CONTENTS else f"/help/{page}") + (f"#{slug}" if slug else "")


# --- from Markdown ----------------------------------------------------------------

_markdown = MarkdownIt("commonmark", {"html": False}).enable("table")


def _read_all(paths: list[Path]) -> Manual:
    pages = {path.stem: _page(path) for path in paths}
    groups: list[tuple[str, list[Page]]] = []
    for line in (folder() / f"{_CONTENTS}.md").read_text(encoding="utf-8").splitlines():
        if heading := re.match(r"\| \*\*(.+?)\*\* *\|", line):
            groups.append((heading[1], []))
        elif (link := re.match(r"\| \[.+?\]\(([\w-]+)\.md\) *\|", line)) and groups:
            groups[-1][1].append(pages[link[1]])
    return Manual(pages, tuple((title, tuple(listed)) for title, listed in groups))


def _page(path: Path) -> Page:
    tokens = _markdown.parse(path.read_text(encoding="utf-8"))
    title = ""
    heads: list[tuple[int, str | None, str, list[str]]] = [(1, None, "", [])]
    taken: Counter[str] = Counter()
    for token, inline in zip(tokens, [*tokens[1:], Token("", "", 0)], strict=True):
        if token.type == "heading_open":
            said = _plain(inline)
            level = int(token.tag[1])
            if level == 1:
                title = said
                continue
            slug = slug_of(said)
            taken[slug] += 1
            if taken[slug] > 1:
                slug = f"{slug}-{taken[slug] - 1}"
            token.attrSet("id", slug)
            heads.append((level, slug, said, []))
        elif token.type == "inline":
            _point_into_help(token)
            if not (heads[-1][2] == _plain(token) or title == _plain(token)):
                heads[-1][3].append(_plain(token))
        elif token.type in ("fence", "code_block"):
            heads[-1][3].append(token.content)
    sections = tuple(
        Section(path.stem, title, slug, said or title, " ".join(" ".join(texts).split()), level)
        for level, slug, said, texts in heads
    )
    html = _markdown.renderer.render(tokens, _markdown.options, {})
    return Page(path.stem, title, Markup(html), sections)  # noqa: S704 - the tool's own manual, and no HTML in it


def _plain(token: Token) -> str:
    """The words of a line, without its marks."""
    if not token.children:
        return token.content
    return "".join(" " if child.type in ("softbreak", "hardbreak") else child.content for child in token.children
                   if child.type != "image")


def slug_of(heading: str) -> str:
    """The anchor GitHub gives a heading. Two spaces make two hyphens."""
    return re.sub(r"\s", "-", re.sub(r"[^\w\s-]", "", heading.lower()).strip())


def _point_into_help(inline: Token) -> None:
    """A page's links lead to the pages of Help, its pictures to Help's, and
    what is not in the manual opens in a tab of its own."""
    for token in inline.children or ():
        if token.type == "link_open":
            target = str(token.attrGet("href"))
            page = re.fullmatch(r"(?:([\w-]+)\.md)?(?:#(.+))?", target)
            if page:
                token.attrSet("href", _address(page[1], page[2]) if page[1] else f"#{page[2]}")
                continue
            token.attrSet("href", re.sub(r"^\.\./\.\./", _PUBLIC_FILES, target))
            token.attrSet("target", "_blank")
            token.attrSet("rel", "noopener")
        elif token.type == "image":
            path = folder() / str(token.attrGet("src"))
            # Its size, so that the page keeps its place while it loads: a
            # link to a section would end up elsewhere.
            with Image.open(path) as opened:
                width, height = opened.size
            token.attrs |= {"src": f"/help/pictures/{path.name}", "width": width, "height": height, "loading": "lazy"}


# --- what a search shows ----------------------------------------------------------


def _excerpt(text: str, wanted: list[str]) -> Markup:
    folded = text.casefold()
    places = [place for word in wanted if (place := folded.find(word)) >= 0]
    # Where folding changes a text's length its places are another's.
    first = min(places) if places and len(folded) == len(text) else 0
    start = 0 if first <= _BEFORE else text.rfind(" ", 0, first - _BEFORE) + 1
    end = len(text) if len(text) - start <= _AROUND else text.rfind(" ", start, start + _AROUND)
    shown = text[start:end if end > start else start + _AROUND]
    pieces = re.split("(" + "|".join(re.escape(word) for word in sorted(wanted, key=len, reverse=True)) + ")", shown,
                      flags=re.IGNORECASE)
    marked = "".join(f"<mark>{escape(piece)}</mark>" if n % 2 else escape(piece) for n, piece in enumerate(pieces))
    return Markup(f"{'… ' if start else ''}{marked}{' …' if start + len(shown) < len(text) else ''}")  # noqa: S704
