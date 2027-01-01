"""Guards that keep the documents true as the code moves under them.

Two things are not prose but a restatement of what the code already knows.
The developer notes' `OMNICHEST_*` table is one: a stale row there is a
broken install rather than a typo. The names the manual's pages show in
bold are the other: a button renamed on a page is renamed in the manual
too.

Written in the style of tests/unit/test_copying.py's AST invariant: read
the real source, derive the real answer, and compare the document to it.
Nothing here asserts anything about *wording*, only about coverage, so
the documents stay free to explain each item however reads best.

Deliberately NOT a CLI command table. Everything must be usable from the
WebUI, without knowing that there is a CLI. A new subcommand is not a
documentation gap; a new *button* is.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from omnichest3d import config, constants, version

REPO_ROOT = Path(__file__).resolve().parents[2]
README = REPO_ROOT / "README.md"
#: The public's short pages: what changed, how to report a problem, what is planned.
CHANGE_LIST = REPO_ROOT / "CHANGELOG.md"
SHORT_PAGES = [CHANGE_LIST, REPO_ROOT / "CONTRIBUTING.md", REPO_ROOT / "docs" / "roadmap.md"]
NOTES = REPO_ROOT / "docs" / "developer-notes.md"
MANUAL = REPO_ROOT / "docs" / "manual"
ARCHITECTURE = REPO_ROOT / "docs" / "architecture"

_ENV_HELPERS = {
    "_env_str", "_env_required_path", "_env_optional_path", "_env_paths", "_env_float", "_env_int", "_env_bool",
}


def _declared_env_vars() -> dict[str, str]:
    """Every OMNICHEST_* name config.py actually reads, mapped to the source
    text of its default.

    The string-literal filter on the first argument is load-bearing: it
    is what excludes the helpers' OWN `os.environ.get(name, default)`
    bodies, whose first argument is a parameter rather than a name.
    """
    tree = ast.parse((REPO_ROOT / "omnichest3d" / "config.py").read_text())
    found: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        target = node.func
        is_helper = isinstance(target, ast.Name) and target.id in _ENV_HELPERS
        is_environ_get = (
            isinstance(target, ast.Attribute)
            and target.attr == "get"
            and isinstance(target.value, ast.Attribute)
            and target.value.attr == "environ"
        )
        if not (is_helper or is_environ_get):
            continue
        name = node.args[0]
        if not (isinstance(name, ast.Constant) and isinstance(name.value, str)):
            continue
        default = ast.unparse(node.args[1]) if len(node.args) > 1 else ""
        found[name.value] = default
    return found


def _env_table() -> dict[str, str]:
    """The developer notes' configuration table, as {name: default cell}."""
    rows: dict[str, str] = {}
    for line in NOTES.read_text().splitlines():
        match = re.match(r"^\|\s*`(OMNICHEST_[A-Z_]+)`\s*\|([^|]*)\|", line)
        if match:
            rows[match.group(1)] = match.group(2).strip()
    return rows


def test_the_notes_document_every_env_var():
    """Every OMNICHEST_* config.py reads has a row, and no others.

    An extra row is as wrong as a missing one - it advertises a knob
    that does nothing.
    """
    assert _env_table().keys() == _declared_env_vars().keys()


def _resolve(default_source: str) -> str:
    """The default's source text, as the string a reader would see.

    A bare name is looked up in constants.py rather than skipped -
    OMNICHEST_EXTRACTION_TIMEOUT_SECONDS' default is EXTRACTION_TIMEOUT_SECONDS,
    and the notes print the number, so the number is what has to be
    checked.
    """
    try:
        return str(ast.literal_eval(default_source))
    except (ValueError, SyntaxError):
        return str(getattr(constants, default_source))


@pytest.mark.parametrize(
    "name, expected",
    [
        ("OMNICHEST_WEBUI_PORT", "9791"),
        ("OMNICHEST_LOG_LEVEL", "INFO"),
        ("OMNICHEST_FREE_SPACE_FLOOR_GB", "50.0"),
        ("OMNICHEST_FREE_SPACE_SAFETY_MARGIN", "1.15"),
        ("OMNICHEST_EXTRACTION_TIMEOUT_SECONDS", "600"),
        ("OMNICHEST_VIEWER_LARGE_MODEL_BYTES", "100000000"),
        ("OMNICHEST_VIEWER_MAX_MODEL_BYTES", "1000000000"),
        ("OMNICHEST_VIEWER_CACHE_BYTES", "2147483648"),
    ],
)
def test_the_notes_state_the_real_default(name, expected):
    """The literal defaults are compared against config.py, not trusted.

    Only the literals. OMNICHEST_CONFIG_PATH's default is built from
    Path.home() and OMNICHEST_THUMBNAIL_WORKERS' is computed from the
    machine's cores and memory - pinning either to a fixed string would
    make this test assert something false on a different machine, so the
    notes describe those two instead and the test below checks that it
    does.

    OMNICHEST_PRINT_ARCHIVE_PATHS is out for a third reason: its default IS a
    literal, but it is the empty string, and `"" in anything` - so a row
    here would pass without asserting a thing. The notes say "unset -
    no archive" in words, which is the only useful form of it.
    """
    assert expected == _resolve(_declared_env_vars()[name])
    assert expected in _env_table()[name]


def test_the_notes_say_which_folders_must_be_set():
    table = _env_table()
    must = {name for name, default in table.items() if default == "None: must be set"}
    assert must == set(config.REQUIRED_FOLDERS)


def test_the_notes_describe_the_two_computed_defaults():
    """The two defaults that are not constants must not be printed as if
    they were - a reader who copies a number here gets a wrong one."""
    table = _env_table()
    assert "computed" in table["OMNICHEST_THUMBNAIL_WORKERS"].lower()
    assert "omnichest3d" in table["OMNICHEST_CONFIG_PATH"]


def test_the_router_list_names_every_router_app_py_includes():
    """The page on the web interface names every router `app.py`
    includes, in its order. It named seven of sixteen, and not the four
    that hold most of what is new: a reader sent to it for the Import
    page found nothing.
    """
    app_py = (REPO_ROOT / "omnichest3d" / "webui" / "app.py").read_text()
    included = re.findall(r"app\.include_router\((routes_\w+)\.router\)", app_py)
    text = (ARCHITECTURE / "web-interface.md").read_text()
    bullet = re.search(r"^- \*\*The routes are split by subject.*?(?=^- )", text, re.M | re.S)
    assert bullet, "web-interface.md has no router bullet"
    named = list(dict.fromkeys(re.findall(r"`(routes_\w+)`", bullet.group(0))))

    assert named == included
    assert len(included) > 10  # the include_router pattern still finds them


def _helper_section() -> str:
    """The architecture's page on the helper."""
    return (ARCHITECTURE / "helper.md").read_text()


def _go_constant(path: str, name: str) -> str:
    """A string constant of the helper's Go source."""
    found = re.search(rf'^\s*{name}\s*=\s*"([^"]+)"', (REPO_ROOT / "helper" / path).read_text(), re.M)
    assert found, f"{path} no longer declares {name}"
    return found.group(1)


def test_the_helper_section_says_where_each_platform_keeps_its_key():
    """The section on the helper names each platform's settings folder
    as the code does, and says how each keeps the key. It was written
    for Windows alone, and told a reader of the security rules that the
    key was sealed on every computer, where on Linux and a Mac it is a
    plain file only the folder's and the file's modes guard."""
    section = _helper_section()
    rows = {
        "Windows": _go_constant("internal/winapi/paths_windows.go", "appFolder"),
        "Linux": _go_constant("internal/linuxdesk/paths.go", "folderName"),
        "Mac": _go_constant("internal/macdesk/paths.go", "AppName"),
    }
    for platform, folder in rows.items():
        row = re.search(rf"^\| {platform} \|.*$", section, re.M)
        assert row and folder in row.group(0), f"no row says where the {platform} helper keeps its settings"

    config_go = (REPO_ROOT / "helper" / "internal" / "config" / "config.go").read_text()
    assert "os.MkdirAll(dir, 0o700)" in config_go and "os.Chmod(tmpName, 0o600)" in config_go
    plain = "func (Secrets) Protect(plain []byte) ([]byte, error)    { return plain, nil }"
    for desk in ("linuxdesk", "macdesk"):
        assert plain in (REPO_ROOT / "helper" / "internal" / desk / "files.go").read_text()
        assert f"`{desk}.Secrets`" in section
    assert "**not encrypted**" in section and "0700" in section and "0600" in section
    assert "DPAPI" in section


def test_the_helper_section_lists_every_helper_download():
    """Every program the Computers page hands out, and its licences, has a row
    in the section's table of endpoints: the table listed the Windows
    `.exe` alone, and not the Mac's zip, the one download that asks for
    no login."""
    from omnichest3d.webui import helper_dist
    from omnichest3d.webui.routes_computers import DOWNLOADS

    section = _helper_section()
    rows = re.findall(r"^\| `GET (\S+)` \|", section, re.M)
    for path in DOWNLOADS.values():
        assert path in rows, f"{path} has no row"
    notices = "/computers/helper/{" + ",".join(helper_dist.PLATFORMS) + "}/" + helper_dist.NOTICES_NAME
    assert notices in rows
    assert "`GET /computers/helper/OmniChest3D-Helper-Mac.zip` | none |" in section


def test_the_helper_page_lists_every_call_of_the_helpers():
    """Every route of the helper's API has a row in the page's table, and
    no other: whoever writes a helper reads the calls there."""
    routes = (REPO_ROOT / "omnichest3d" / "webui" / "routes_helper_api.py").read_text()
    made = {f"{verb.upper()} {path}" for verb, path in re.findall(r'^@router\.(\w+)\("([^"]+)"', routes, re.M)}
    rows = set(re.findall(r"^\| `((?:GET|POST|DELETE) /[^`]*)` \|", _helper_section(), re.M))

    assert {row for row in rows if "/computers/helper/" not in row} == made
    assert len(made) > 10  # the route pattern still finds them


def _slugify(heading: str) -> str:
    """GitHub's heading-anchor rules, as far as this project uses them.

    Note it does NOT collapse runs of whitespace: "`fav:no` / `wish:no`"
    loses the slash and keeps both spaces, which is why a real anchor
    can contain a double hyphen. Collapsing here would make this test
    reject links that work.
    """
    text = re.sub(r"`([^`]*)`", r"\1", heading)
    text = re.sub(r"\*\*?([^*]*)\*\*?", r"\1", text)
    text = re.sub(r"[^\w\s-]", "", text.lower())
    return re.sub(r"\s", "-", text.strip())


def _all_docs() -> list[Path]:
    return sorted({README, *SHORT_PAGES, REPO_ROOT / "architecture.md", *(REPO_ROOT / "docs").rglob("*.md")})


def _reference_docs() -> list[Path]:
    """Every document but the README, the public's other short pages and
    the manual's, which open with what the reader came to do."""
    return [path for path in _all_docs() if path not in (README, *SHORT_PAGES) and MANUAL not in path.parents]


def _doc_id(path: Path) -> str:
    """A test id by relative path: two documents are called README.md."""
    return str(path.relative_to(REPO_ROOT))


def test_every_doc_link_resolves():
    """Every relative markdown link across the documentation resolves -
    the file exists, and a #fragment matches a real heading.

    The documents lean on each other by design: each links out for what
    another holds rather than restating it. That
    only works while the links land, and the docs convention explicitly
    allows renaming a heading with few citations - which silently breaks
    them. This is the thing that notices.
    """
    anchors = {
        path: {_slugify(m.group(1)) for m in re.finditer(r"^#{1,6}\s+(.*?)\s*$", path.read_text(), re.M)}
        for path in _all_docs()
    }
    broken = []
    for path in _all_docs():
        for label, target in re.findall(r"\[([^\]]*)\]\(([^)\s]+)\)", path.read_text()):
            if target.startswith(("http://", "https://", "mailto:")):
                continue
            if target.startswith("#"):
                destination, fragment = path, target[1:]
            else:
                relative, _, fragment = target.partition("#")
                destination = (path.parent / relative).resolve()
            if not destination.exists():
                broken.append(f"{path.name}: [{label}]({target}) - no such file")
            elif fragment and destination in anchors and fragment not in anchors[destination]:
                broken.append(f"{path.name}: [{label}]({target}) - no such heading")
    assert not broken, "broken documentation links:\n  " + "\n  ".join(broken)


def _lines_outside_code_fences(text: str) -> list[str]:
    """Markdown minus its fenced blocks.

    Load-bearing, not tidiness: the developer notes' install snippet has the
    shell comments `# Debian trixie / Ubuntu 24.04 and newer` and
    `# Debian bookworm and older...`, which are headings to a naive
    line scan and are not headings to a reader.
    """
    out, fenced = [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        out.append("" if fenced else line)
    return out


def _sections(path: Path) -> list[str]:
    """Heading text for every level-1 and level-2 section of a document,
    excluding its title, its synopsis, and numbered entries.

    Numbered entries are excluded because they are indexed by their own
    table rather than by the synopsis prose. Everything else is
    structure, and structure is what a reader needs listed before they
    scroll.
    """
    found = []
    for line in _lines_outside_code_fences(path.read_text())[1:]:
        match = re.match(r"^#{1,2} (.+)$", line)
        if match and match.group(1) != "Synopsis" and not re.match(r"^\d+\.", match.group(1)):
            found.append(match.group(1))
    return found


def _synopsis_body(path: Path) -> str:
    """The synopsis section only - from `## Synopsis` up to the next
    heading at the same level or above."""
    lines = _lines_outside_code_fences(path.read_text())
    start = lines.index("## Synopsis")
    for offset, line in enumerate(lines[start + 1 :], start=start + 1):
        if re.match(r"^#{1,2} ", line):
            return "\n".join(lines[start:offset])
    return "\n".join(lines[start:])


@pytest.mark.parametrize("path", _reference_docs(), ids=_doc_id)
def test_every_synopsis_indexes_its_own_document(path: Path):
    """A synopsis is an index, not just a description.

    Every section of the document has to be reachable from the top -
    A bugfix file runs to 24,000 lines, and a
    reader who cannot see the shape from the first screen reads neither.
    A new section that nobody indexed fails here.
    """
    body = _synopsis_body(path)
    # _slugify, not a local copy: it is the same rule test_every_doc_
    # link_resolves already checks these links against, so the index and
    # the link check cannot disagree about what an anchor is.
    missing = [h for h in _sections(path) if f"(#{_slugify(h)})" not in body]
    assert not missing, f"{path.name}'s synopsis does not link to: {missing}"


@pytest.mark.parametrize("path", _reference_docs(), ids=_doc_id)
def test_every_document_opens_with_a_synopsis(path: Path):
    """Each document says what it holds before it starts holding it.

    The set is only readable as a set if every file answers "what is this
    for, and what is deliberately NOT in it" up front - five of them are
    distinguished from each other by that answer alone (open work vs.
    completed work vs. rejected vs. deferred vs. point-in-time record),
    and a reader who guesses wrong files something in the wrong place.

    The synopsis must also come FIRST among the headings: a synopsis
    three sections down is a section, not an orientation.
    """
    headings = [line for line in path.read_text().splitlines() if line.startswith("## ")]
    assert headings, f"{path.name} has no sections at all"
    assert headings[0] == "## Synopsis", (
        f"{path.name} must open with a '## Synopsis' section; its first heading is {headings[0]!r}"
    )


def test_the_change_list_begins_with_this_version():
    """Here and not in test_version.py: a push of documents alone runs this file."""
    newest = re.search(r"^## (\S+) \((.+)\)$", CHANGE_LIST.read_text(), re.M)

    assert newest[1] == version.VERSION.removesuffix(".dev0")
    assert (newest[2] == "not yet released") == version.VERSION.endswith(".dev0")


# --- the manual ------------------------------------------------------


def test_the_manual_lists_every_page_it_has():
    listed = set(re.findall(r"\]\(([\w-]+\.md)\)", (MANUAL / "README.md").read_text()))
    assert listed == {path.name for path in MANUAL.glob("*.md")} - {"README.md"}


def test_every_page_of_the_manual_ends_with_a_link_to_the_next():
    """Each page of the manual ends with a link to the next. The order is
    the index's, and the last page has none."""
    pages = re.findall(r"\[([^\]]+)\]\(([a-z-]+\.md)\)", (MANUAL / "README.md").read_text())
    for (_title, page), (next_title, next_page) in zip(pages, pages[1:], strict=False):
        assert (MANUAL / page).read_text().endswith(f"\n\n---\n\nNext page: [{next_title}]({next_page})\n"), page
    assert "Next page:" not in (MANUAL / pages[-1][1]).read_text()


#: The buttons of Unraid's own pages.
_UNRAIDS = {
    "Add another Path, Port, Variable, Label or Device",
    "Check for Updates",
    "Apps",
    "Console",
    "Install",
    "apply update",
}
#: Names of the Mac's own System Settings.
_MACS = {"Files & Folders", "Network Volumes", "Privacy & Security", "System Settings"}
#: Names a template puts together from a value: these packs' number stands
#: in the middle, and the Log page's levels are listed by Python.
_COMPOSED = {"Forget all", "Forget these", "WARNING and above"}


def _said_by_the_tool() -> str:
    """Every text of the tool's pages, code and helper, and of the Docker
    template, on one line, without the tags."""
    import html

    texts = []
    for folder, suffixes in (("omnichest3d", {".html", ".py", ".js"}), ("helper", {".go"}), ("docker", {".xml"})):
        for path in sorted((REPO_ROOT / folder).rglob("*")):
            if path.suffix in suffixes and "static/three" not in path.as_posix():
                texts.append(html.unescape(re.sub(r"</?(?:code|strong|em|span)[^>]*>", "", path.read_text())))
    return re.sub(r"\s+", " ", " ".join(texts)).replace("’", "'").lower()


def _names_in_bold(page: str) -> set[str]:
    """What a page of the manual shows in bold, but the sentences: a warning,
    or the fault a list is about, ends in a period. *A / B* is two names,
    and *Rename … packs* is what stands on both sides of a number."""
    page = re.sub(r"```.*?```", "", page, flags=re.S)
    names = set()
    for bold in re.findall(r"\*\*(.+?)\*\*", page, re.S):
        text = re.sub(r"\s+", " ", bold).strip("`").replace("’", "'")
        if not text.endswith("."):
            names |= {part.strip() for name in text.split(" / ") for part in name.split(" … ")}
    return names


def test_the_manuals_page_about_formats_lists_what_the_tool_does_with_each():
    """A format the tool learns to draw, or to count as a model, moves on the
    page too."""
    from omnichest3d.execution.thumbnailing import RENDERABLE_EXTS
    from omnichest3d.webui.viewer import MESH_ROUTE_EXTS

    page = (MANUAL / "model-formats.md").read_text()
    listed: dict[tuple[str, str], list[str]] = {}
    for line in page.splitlines():
        cells = [cell.strip() for cell in line.split("|")]
        if len(cells) == 7 and cells[2].startswith("`."):
            listed.setdefault((cells[3], cells[4]), []).extend(re.findall(r"`\.(\w+)`", cells[2]))
    in_3d, pictures = set(MESH_ROUTE_EXTS), set(RENDERABLE_EXTS) - set(MESH_ROUTE_EXTS)
    neither = set(constants.MODEL_EXTS) - set(RENDERABLE_EXTS)
    assert {marks: sorted(exts) for marks, exts in listed.items()} == {
        ("✅", "✅"): sorted(in_3d),
        ("❌", "✅"): sorted(pictures),
        ("❌", "❌"): sorted(neither),
    }
    # The numbers said in words.
    said = " ".join(page.split())
    assert f"recognizes {len(constants.MODEL_EXTS)} kinds of model file. It opens {len(in_3d)} of them" in said
    assert f"a thumbnail of {len(pictures)} more" in said
    assert f"opens {len(in_3d)} model formats" in (MANUAL / "pack-page.md").read_text()
    readme = " ".join((REPO_ROOT / "README.md").read_text().split())
    assert f"recognizes {len(constants.MODEL_EXTS)} kinds of model file and opens {len(in_3d)} of them" in readme


def test_every_name_the_manual_shows_in_bold_is_in_the_tool():
    """A button, a label or a page renamed in the tool is renamed in the
    manual too. The README's headings, which the manual replaced, named a
    button for weeks after it had another text."""
    said = _said_by_the_tool()
    missing = {
        f"{path.name}: {name}"
        for path in MANUAL.glob("*.md")
        for name in _names_in_bold(path.read_text()) - _UNRAIDS - _MACS - _COMPOSED
        if name.lower() not in said
    }
    assert sorted(missing) == []


def test_the_manual_names_real_variables_and_their_defaults():
    """The manual lists the variables a user may want, not all of them."""
    rows = re.findall(r"^\| `(OMNICHEST_\w+)` \| `?([^|`]+)`? \|", (MANUAL / "settings.md").read_text(), re.M)
    declared = _declared_env_vars()
    assert len(rows) >= 10 and {name for name, _ in rows} <= declared.keys()
    assert not {
        name: default
        for name, default in rows
        if default[0].isdigit() and float(default) != float(_resolve(declared[name]))
    }


def test_every_picture_of_the_manual_is_shown_and_there():
    """A picture no page shows is a left-over, and test_every_doc_link_resolves
    says when one is missing."""
    picture = re.compile(r"\]\((?:\S*/)?pictures/([\w-]+\.webp)\)")
    shown = {name for path in _all_docs() for name in picture.findall(path.read_text())}
    assert {path.name for path in (MANUAL / "pictures").iterdir()} == shown


def _first_column(page: str, heading: str) -> set[str]:
    """The names in bold in the first column of the tables under a heading."""
    section = re.split(r"^## ", page, flags=re.M)
    [body] = [part for part in section if part.startswith(f"{heading}\n")]
    cells = [line.split("|")[1] for line in body.splitlines() if line.startswith("|")]
    return {name for cell in cells for name in re.findall(r"\*\*(.+?)\*\*", cell)}


def test_the_manuals_page_about_importing_names_what_the_page_shows():
    """An issue or a section renamed on the Import page is renamed there too."""
    from omnichest3d.report import render
    from omnichest3d.report.models import NeedsAttentionReason

    page = (MANUAL / "importing.md").read_text()
    issues = {render.reason_label(reason.value) for reason in NeedsAttentionReason}
    issues |= {*constants.ORPHAN_TYPE_BUCKETS.values(), render.NO_MATCHING_DOWNLOAD}
    assert _first_column(page, "Attention required") <= issues
    source = Path(render.__file__).read_text()
    sections = _first_column(page, "Prepare")
    assert sections and not {name for name in sections if f">{name} (" not in source}


# --- the licenses of what the tool ships ----------------------------


def test_the_license_page_names_every_python_package():
    """docs/third-party.md has a row for each package in requirements.lock,
    and no other: a package that comes with an upgrade brings a license."""
    page = (REPO_ROOT / "docs" / "third-party.md").read_text()
    section = page[page.index("\n## Python packages") : page.index("\n## In the Docker image")]
    named = re.findall(r"^\| ([a-z0-9-]+) \|", section, re.M)
    locked = re.findall(r"^([A-Za-z0-9._-]+)==", (REPO_ROOT / "requirements.lock").read_text(), re.M)
    assert named == sorted(name.lower().replace("_", "-") for name in locked)


# --- citations from source to documentation ---
#
# Source docstrings cite `architecture.md`'s sections by name, which is
# how a reader gets from a function to the reasoning behind it. A
# citation of a heading that does not exist sends the reader nowhere.
#
# `architecture.md` is the front page of docs/architecture/, and a section
# of it is one that its table of the subjects links to: the reader opens
# the page the code names and finds the section there by its name.
#
# **What counts as resolving, decided here rather than left implicit:** an
# exact heading, a heading a citation is the START or the END of ("Part 1"
# for "Part 1: the STL viewer"; "Opening a pack folder locally…" for a
# heading that has since gained a "*Partial* —" prefix), or a **bold
# bullet** lead-in ("HTTP-only, no built-in TLS"). The last two are how
# people really cite a document, all three are unambiguous to a reader,
# and the alternative - rewriting forty citations to be exact and then
# keeping them exact - buys nothing. What is refused is a citation that
# matches NOTHING, which is the whole of what went wrong.

_CITATION = re.compile(
    r"((?:docs/(?:plan/|research/|architecture/)?)?[A-Za-z0-9_-]+\.md)(?:'s)?,?\s*"  # the document
    r"((?:[\"“][^\"”]{2,140}[\"”](?:\s*(?:,|and|\+|or)\s*)?)+)"  # one or more quoted headings
)
_QUOTED = re.compile(r"[\"“]([^\"”]{2,140})[\"”]")
#: Comment and docstring furniture to take off the front of a line
#: before citations are looked for, so one wrapped across two lines is
#: still one string. `#:` is here because it is Sphinx-style and the
#: review's own throwaway script left the `:` behind, which invented
#: three citations nobody had written.
_LEAD_IN = re.compile(r"^\s*(#:|#|//|--|\*|<!--)?\s*")
_SOURCE_SUFFIXES = {".py", ".go", ".sh", ".html", ".js", ".css"}


def _normalise_heading(text: str) -> str:
    """Compared without emphasis, backticks, runs of space, case - or a
    trailing full stop, because a bold bullet ends in one ("**HTTP-only,
    no built-in TLS.**") and nobody cites it with the stop."""
    plain = re.sub(r"\s+", " ", text.replace("*", "").replace("`", "")).strip().lower()
    return plain.rstrip(" .:—-")


def _subjects() -> list[tuple[str, str]]:
    """(name, link) of every page and section in the table of the
    subjects on `architecture.md`, in its order."""
    text = (REPO_ROOT / "architecture.md").read_text()
    table = text[text.index("\n## The subjects\n") :]
    return re.findall(r"\[([^\]]+)\]\((docs/architecture/[^)]+)\)", table)


def test_the_front_page_lists_every_section_of_every_page():
    """The table on `architecture.md` names each page of
    docs/architecture/ and its sections, as the pages do and in their
    order, so a citation of a section leads somewhere. No name is there
    twice, since the code cites a section by its name alone."""
    listed = _subjects()
    wanted = []
    for link in dict.fromkeys(link.partition("#")[0] for _, link in listed):
        path = REPO_ROOT / link
        wanted.append((path.read_text().partition("\n")[0].removeprefix("# "), link))
        wanted += [(name, f"{link}#{_slugify(name)}") for name in _sections(path) if name != "Where the code is"]

    assert listed == wanted
    assert {link for _, link in listed if "#" not in link} == {
        str(path.relative_to(REPO_ROOT)) for path in ARCHITECTURE.glob("*.md")
    }
    names = [_normalise_heading(name) for name, _ in listed]
    assert sorted(names) == sorted(set(names))


def _cited_documents() -> dict[str, tuple[set[str], set[str]]]:
    """{how a citation may spell a document: (headings, bold bullets)}."""
    found = {}
    for path in _all_docs():
        text = path.read_text()
        headings = {_normalise_heading(m.group(1)) for m in re.finditer(r"^#{1,6}\s+(.*?)\s*$", text, re.M)}
        bullets = {
            _normalise_heading(m.group(1))
            for m in re.finditer(r"^\s*[-*]?\s*\*\*(.+?)\*\*", text, re.M)
        }
        if path == REPO_ROOT / "architecture.md":
            headings |= {_normalise_heading(name) for name, _ in _subjects()}
        found[str(path.relative_to(REPO_ROOT))] = (headings, bullets)
        # The bare name goes to the first document that has it, so
        # another folder's README.md never stands in for the README.
        found.setdefault(path.name, (headings, bullets))
    return found


def _source_files() -> list[Path]:
    found = []
    for folder in ("omnichest3d", "tests", "helper", "tools", "scripts"):
        for path in (REPO_ROOT / folder).rglob("*"):
            if not path.is_file() or path.suffix not in _SOURCE_SUFFIXES:
                continue
            if "static/three" in path.as_posix() or path.name in ("test_docs.py", "test_records.py"):
                # Vendored three.js is not ours, and these files are full of
                # document names beside quoted strings BECAUSE it is the
                # thing doing the checking.
                continue
            found.append(path)
    return found


def _citations_in(path: Path) -> list[tuple[str, str, int]]:
    """(document, heading, line) for every citation in one file."""
    flat, starts = "", []
    for number, line in enumerate(path.read_text(errors="replace").splitlines(), start=1):
        starts.append((len(flat), number))
        flat += _LEAD_IN.sub("", line) + " "

    def line_of(position: int) -> int:
        line = 1
        for start, number in starts:
            if start > position:
                break
            line = number
        return line

    found = []
    for match in _CITATION.finditer(flat):
        for heading in _QUOTED.findall(match.group(2)):
            found.append((match.group(1), heading, line_of(match.start())))
    return found


def test_every_documentation_citation_resolves():
    """A docstring that cites a heading which is not there is worse than
    one that cites nothing: it sends a reader to look for something, and
    it reads as though it had been checked."""
    documents = _cited_documents()
    dangling = []
    for path in _source_files():
        for document, heading, line in _citations_in(path):
            if document not in documents:
                continue  # a document this project does not own
            headings, bullets = documents[document]
            wanted = _normalise_heading(heading)
            if wanted in headings or wanted in bullets:
                continue
            if any(real.startswith(wanted) or real.endswith(wanted) for real in headings):
                continue
            dangling.append(f"{path.relative_to(REPO_ROOT)}:{line}: {document}, {heading!r}")

    assert not dangling, (
        "citations naming a heading that does not exist:\n  " + "\n  ".join(sorted(dangling))
    )


def test_the_citation_check_can_tell_a_dangling_one_from_a_real_one():
    """The guard's own guard: a check that quietly matched everything
    would pass this suite for ever while the citations rotted."""
    documents = _cited_documents()
    headings, bullets = documents["architecture.md"]

    assert _normalise_heading("Pack covers") in headings
    assert _normalise_heading("Data on the disk is the source of truth.") in bullets
    assert _normalise_heading("Hiding packs and categories") not in headings | bullets
    assert not any(h.startswith(_normalise_heading("Hiding packs and categories")) for h in headings)


# --- what the repository carries about a private network -----

#: RFC 1918 ranges, which is what a private LAN address looks like.
_PRIVATE_ADDRESS = re.compile(r"\b(?:10|127)\.\d{1,3}\.\d{1,3}\.\d{1,3}\b|\b192\.168\.\d{1,3}\.\d{1,3}\b")

#: The two that may stay, and why. `192.168.1.10` and `192.168.1.50` are
#: the generic examples the helper and the manual show a user who has to
#: type an address; `127.0.0.1` is the loopback, which is not anybody's
#: network. Everything else in a private range is somebody's real
#: machine.
_ALLOWED_ADDRESSES = re.compile(r"^(?:127\.0\.0\.1|192\.168\.1\.(?:10|50))$")


def test_no_real_lan_address_is_committed():
    """Keep the handle, replace the addresses. Community Applications
    needs a public template repository, and a repository published with
    the image carries whatever it carries - which was `192.168.2.x` in
    twenty files, both printers among them.

    Documentation addresses (RFC 5737's `192.0.2.0/24`) are what those
    became, so the documents still line up octet for octet while naming
    nobody's network.
    """
    found = []
    for path in _source_and_document_files():
        text = path.read_text(errors="replace")
        for line_number, line in enumerate(text.splitlines(), start=1):
            for address in _PRIVATE_ADDRESS.findall(line):
                if _ALLOWED_ADDRESSES.match(address):
                    continue
                # Moonraker prints its own trusted_clients defaults, and
                # a quoted CIDR range is not an address.
                if f"{address}/" in line or "0.0/16" in line or "0.0/12" in line:
                    continue
                found.append(f"{path.relative_to(REPO_ROOT)}:{line_number}: {address}")

    assert not found, (
        "a real LAN address is committed; use RFC 5737 documentation addresses "
        "(192.0.2.x, 198.51.100.x, 203.0.113.x):\n  " + "\n  ".join(found)
    )


def _source_and_document_files() -> list[Path]:
    """Everything a published repository would carry, minus what is
    generated or vendored."""
    found = []
    for folder in ("omnichest3d", "tests", "helper", "tools", "scripts", "docs", ".gitea", "docker"):
        for path in (REPO_ROOT / folder).rglob("*"):
            if not path.is_file() or path.suffix not in {*_SOURCE_SUFFIXES, ".md", ".yml", ".ps1", ".json", ".xml"}:
                continue
            if "static/three" in path.as_posix() or path.name == "test_docs.py":
                continue
            found.append(path)
    return found + [REPO_ROOT / "README.md", REPO_ROOT / "architecture.md", REPO_ROOT / "Dockerfile"]
