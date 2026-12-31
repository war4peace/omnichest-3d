"""Help: the manual in the web interface (webui/manual.py, routes_help.py)."""

from __future__ import annotations

import re
from html import unescape
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from omnichest3d.planning import pack_renames
from omnichest3d.webui import manual
from omnichest3d.webui.app import create_app
from tests.unit.test_docs import _slugify
from tests.unit.test_webui_auth import _complete_setup, _config

REPO_ROOT = Path(__file__).parents[2]
MANUAL = REPO_ROOT / "docs" / "manual"


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(_config(tmp_path))) as c:
        yield c


def _slugs(page: manual.Page) -> set[str]:
    return {section.slug for section in page.sections if section.slug}


def test_every_page_of_the_manual_is_in_the_list_once():
    read = manual.manual()
    listed = [page.key for _, pages in read.groups for page in pages]
    assert sorted([*listed, "README"]) == sorted(path.stem for path in MANUAL.glob("*.md"))
    assert [title for title, _ in read.groups] == ["Start here", "Your library", "Printing", "Running the tool"]


def test_every_link_and_picture_of_a_page_leads_somewhere():
    read = manual.manual()
    inside = 0
    for page in read.pages.values():
        for opening in re.findall(r"<a [^>]+>", page.html):
            target = unescape(re.search(r'href="([^"]+)"', opening)[1])
            if link := re.fullmatch(r"(/help(?:/([\w-]+))?)?(?:#(.+))?", target):
                led_to = read.pages[link[2] or "README"] if link[1] else page
                assert link[3] is None or link[3] in _slugs(led_to), f"{page.key}: {target}"
                assert "target=" not in opening
                inside += 1
            else:
                assert target.startswith("https://"), f"{page.key}: {target}"
                assert 'target="_blank"' in opening and 'rel="noopener"' in opening
        for name in re.findall(r'src="/help/pictures/([^"]+)"', page.html):
            assert manual.picture(name) == MANUAL / "pictures" / name
        assert page.html.count("<img ") == page.html.count('src="/help/pictures/') == page.html.count(" width=")
    assert inside > 50


def test_a_heading_has_the_anchor_that_github_gives_it():
    headings = [
        line.lstrip("# ")
        for path in MANUAL.glob("*.md")
        for line in re.sub(r"```.*?```", "", path.read_text(encoding="utf-8"), flags=re.S).splitlines()
        if re.match(r"##+ ", line)
    ]
    slugs = {slug for page in manual.manual().pages.values() for slug in _slugs(page)}
    assert {_slugify(heading) for heading in headings} == slugs


def test_two_headings_of_one_name_have_two_anchors(tmp_path):
    page = tmp_path / "twice.md"
    page.write_text("# Twice\n\n## Steps\n\nOne.\n\n## Steps\n\nTwo.\n")
    assert [section.slug for section in manual._page(page).sections] == [None, "steps", "steps-1"]


def test_html_in_a_page_is_shown_and_not_taken_over(tmp_path):
    page = tmp_path / "html.md"
    page.write_text("# A page\n\n<script>alert(1)</script>\n")
    assert "<script" not in manual._page(page).html


def test_every_page_of_the_tool_opens_a_section_that_exists():
    read = manual.manual()
    for pattern, target in manual._FITTING:
        page, _, slug = target.partition("#")
        assert not slug or slug in _slugs(read.pages[page]), f"{pattern}: {target}"


@pytest.mark.parametrize(
    ("path", "address"),
    [
        ("/login", "/help/troubleshooting#signing-in"),
        ("/setup", "/help/first-setup"),
        ("/setup/library", "/help/first-setup#add-your-first-library"),
        ("/packs", "/help/finding-packs"),
        ("/packs/12", "/help/pack-page"),
        ("/packs/12/models/3/view", "/help/pack-page#look-at-a-model"),
        ("/printers/4", "/help/printers"),
        ("/computers", "/help/slicer"),
        ("/admin/libraries", "/help/libraries"),
        ("/admin/libraries/2/cleanup", "/help/cleaning-up"),
        ("/admin/libraries/2/names/list", "/help/organizing#tidy-many-names-at-once"),
        ("/admin/restart/confirm", "/help"),
        ("/nowhere", "/help"),
    ],
)
def test_the_button_leads_to_the_page_that_fits(path, address):
    assert manual.address_for(path) == address


def test_the_menus_pages_each_have_a_page_of_the_manual():
    templates = Path(manual.__file__).parent / "templates"
    linked = set()
    for name in ("base.html", "admin/_nav.html"):
        linked |= set(re.findall(r'href="(/[\w/]+)"', (templates / name).read_text(encoding="utf-8")))
    linked |= {f"/admin/{key}" for key in ("import", "libraries", "categories", "database", "settings", "users")}
    assert len(linked) > 10
    assert {path for path in linked if manual.address_for(path) == "/help"} <= {"/", "/admin/restart/confirm"}


def test_a_search_finds_the_sections_with_every_word():
    found = manual.search("Forgot  PASSWORD")
    assert found[0].section.address == "/help/accounts#the-only-admin-forgot-the-password"
    assert all("forgot" in f"{each.section.title} {each.section.text}".casefold() for each in found)
    assert "<mark>password</mark>" in found[0].excerpt
    assert manual.search("forgot xyzzy") == []
    assert manual.search("  ") == []


def test_a_search_shows_a_sections_text_as_text(tmp_path):
    page = tmp_path / "text.md"
    page.write_text("# A page\n\n## Signs\n\n" + "word " * 60 + "a `<b>` & more\n")
    [_, section] = manual._page(page).sections
    excerpt = manual._excerpt(section.text, ["<b>"])
    assert excerpt.startswith("… word") and excerpt.endswith("a <mark>&lt;b&gt;</mark> &amp; more")


def test_help_is_read_without_signing_in(client):
    for address in ("/help", "/help/importing", "/help/search?q=tag", "/help/pictures/prints.webp"):
        assert client.get(address, follow_redirects=False).status_code == 200, address
    assert client.get("/help/nowhere").status_code == 404
    assert client.get("/help/pictures/nothing.webp").status_code == 404
    assert client.get("/help/pictures/..%2FREADME.md").status_code == 404


def test_the_button_is_there_before_and_after_signing_in(client):
    button = '<a class="site-help" href="{}" target="_blank"'
    assert button.format("/help/first-setup") in client.get("/setup").text
    _complete_setup(client)
    assert button.format("/help/first-setup") in client.get("/setup/theme").text
    client.cookies.clear()
    assert button.format("/help/troubleshooting#signing-in") in client.get("/login").text
    assert "site-help" not in client.get("/help").text


def test_the_helpers_menu_opens_the_contents(client):
    """The helper holds the address of Help itself: "Open the manual" works before the helper is paired."""
    source = (REPO_ROOT / "helper" / "internal" / "protocol" / "protocol.go").read_text(encoding="utf-8")
    path = re.search(r'manualPath += "([^"]+)"', source)
    assert path is not None
    page = client.get(path[1], follow_redirects=False)
    assert page.status_code == 200 and "The OmniChest 3D manual</h1>" in page.text


def test_a_search_says_what_was_looked_for_as_text(client):
    page = client.get("/help/search", params={"q": "<i>xyzzy</i>"}).text
    assert "&lt;i&gt;xyzzy&lt;/i&gt;" in page and "<i>xyzzy" not in page


def test_a_changed_page_is_read_again(tmp_path, monkeypatch):
    def write(key: str, text: str) -> None:
        (tmp_path / f"{key}.md").write_text(text)

    write("README", "# Manual\n\n| Page | Content |\n|---|---|\n| **A** | |\n| [One](one.md) | |\n")
    write("one", "# One\n\nBefore.\n")
    monkeypatch.setattr(manual, "folder", lambda: tmp_path)
    monkeypatch.setattr(manual, "_read", None)
    assert "Before." in manual.manual().pages["one"].html
    write("one", "# One\n\nAfterwards.\n")
    assert "Afterwards." in manual.manual().pages["one"].html


def test_the_manual_names_every_naming_rule_with_its_example():
    page = "organizing"
    table = (MANUAL / f"{page}.md").read_text(encoding="utf-8").split("### The naming rules")[1].split("\n## ")[0]
    rows = [re.split(r" *\| *", line.strip("| ")) for line in table.splitlines() if line.startswith("| **")]
    said = {row[0].strip("*"): tuple(re.findall(r"`([^`]+)`", row[1])) for row in rows}
    expected = {
        pack_renames.RULE_LABELS[rule]: (shown.before, shown.after) for rule, shown in pack_renames.RULES_SHOWN.items()
    }
    assert {label: tuple(name.replace("␣", " ") for name in names) for label, names in said.items()} == expected
    assert list(said) == list(expected)
