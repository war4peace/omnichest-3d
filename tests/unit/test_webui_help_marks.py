"""Each page's explanations behind a (?) beside what they explain.

The description of Tags, Prints, Printers and Computers, and the lines
beside the helper's Copy button, its size and Pair a computer, stand
behind a (?) as the one beside the search box; "has not been run yet
this session" is the Run button's tooltip.

The mark and its text are one macro, _macros.html's help, which the pack
list's how to search uses too. Whether the text shows on a hover, inside
the window, is tests/browser/test_help_marks.py's.
"""

import re

import pytest
from fastapi.testclient import TestClient

from omnichest3d.config import Config
from omnichest3d.webui.app import create_app
from omnichest3d.webui.pipeline_jobs import JobState


@pytest.fixture
def config(tmp_path):
    for d in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / d).mkdir()
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=0.0,
        free_space_safety_margin=1.15,
    )


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        page = c.get("/setup").text
        c.post(
            "/setup",
            data={
                "display_name": "owner",
                "password": "testpass123",
                "confirm_password": "testpass123",
                "csrf_token": re.search(r'name="csrf_token" value="([^"]+)"', page).group(1),
            },
            follow_redirects=False,
        )
        yield c


def _help(page: str, help_id: str) -> str:
    """The text behind the mark `help_id`. It holds no span of its own,
    so the first two closing spans end it and the mark."""
    found = re.findall(
        r'<span class="help"><button type="button" class="help-mark" aria-label="[^"]+" '
        rf'aria-describedby="{help_id}">\?</button><span class="help-text" id="{help_id}" role="tooltip">'
        r"(.*?)</span></span>",
        page,
        re.S,
    )
    assert len(found) == 1, f"{help_id}: {len(found)} marks"
    return " ".join(found[0].split())


def _flat(page: str) -> str:
    return " ".join(page.split())


@pytest.mark.parametrize(
    ("path", "heading", "help_id", "words"),
    [
        ("/tags", "h2>Tags", "tags-help", "A tag belongs to the pack, not to the folder it sits in."),
        ("/prints", "h2>Prints", "prints-help", "The sliced files the tool found"),
        ("/printers", "h2>Printers", "printers-help", "What each printer is doing now, and what it printed."),
        ("/computers", "h2>My computers", "computers-help", "Computers paired with your account."),
        ("/computers", "h3>Pair a computer", "pair-help", "Start pairing in the helper, then type the code it shows."),
        # An admin's: the scan on the Prints page's title row, and what
        # it reads in the page's (?).
        ("/prints", "h2>Prints", "prints-help", "The scan reads the sliced <code>.gcode</code>"),
    ],
)
def test_an_explanation_is_behind_a_mark_in_its_heading_and_nowhere_else(client, path, heading, help_id, words):
    page = client.get(path).text

    tag = heading.split(">")[0]
    title = re.search(rf"<{heading} (<span class=\"help\">.*?)</{tag}>", page, re.S)
    assert title, f"no mark in <{heading}>"
    assert f'aria-describedby="{help_id}"' in title.group(1)
    assert words in _help(page, help_id)
    # Said once: the paragraph it was is gone.
    assert _flat(page).count(words) == 1


def test_the_prints_totals_stay_under_the_title(client):
    """Under the title's row, which holds an admin's scan."""
    page = _flat(client.get("/prints").text)

    assert re.search(
        r'</h2> <div class="admin-actions" id="print-archive-actions">.*?</div> ?</div> '
        r'<p class="meta"> 0 jobs read from your print archive.</p>',
        page,
    )


def test_the_scan_s_button_is_on_the_prints_title_row(client):
    """Title, (?), button, as each section's row on the Import page was,
    the scan's own was there."""
    page = client.get("/prints").text

    row = re.search(r'<div class="page-head">\s*<h2>Prints <span class="help">.*?</h2>(.*?)\n</div>', page, re.S)
    assert re.findall(r">([^<>]+)</(?:button|a|span)>", row.group(1)) == ["Scan for prints"]


def test_an_admin_s_tag_notes_go_behind_the_mark_too(client):
    assert "change the tag for <strong>everybody</strong>" in _help(client.get("/tags").text, "tags-help")


# --- the Import page's panels ---

# Each Run button's tooltip while its job has not run this session,
# Pre-check's too. The thumbnails' button went with their panel, and
# Reconcile's and Cover Backfill's with theirs.
_NOT_RUN = {
    "Prepare": "No import has been run yet this session.",
}


def _button(page: str, label: str) -> str:
    return re.search(rf'<button type="submit"[^>]*>{label}</button>', page).group(0)


def test_a_panel_not_run_yet_says_so_in_its_button_s_tooltip(client):
    page = client.get("/admin/import").text

    for label, words in _NOT_RUN.items():
        assert f'title="{words}"' in _button(page, label)
        # And nowhere else: the panel under the button says nothing.
        assert _flat(page).count(words) == 1
    assert "this session" not in client.get("/admin/print-archive/scan/status").text


def test_the_scan_not_run_yet_says_so_in_its_button_s_tooltip(client):
    """On the Prints page."""
    page = client.get("/prints").text

    words = "The print archive has not been scanned yet this session."
    assert f'title="{words}"' in _button(page, "Scan for prints")
    assert _flat(page).count(words) == 1


def test_the_thumbnail_button_s_old_tooltip_is_gone(client):
    assert "Renders the thumbnails of every library" not in client.get("/admin/import").text


def test_a_panel_that_has_run_has_no_such_tooltip(client):
    state = client.app.state
    state.pipeline_jobs.current = JobState(
        action="precheck", status="succeeded", started_at="2026-11-26T08:00:00+00:00", summary="precheck done."
    )

    page = client.get("/admin/import").text

    for label in _NOT_RUN:
        assert "title=" not in _button(page, label)


def test_the_import_page_holds_only_its_tabs(client):
    """It has no sections for the work that each library's refresh does."""
    page = client.get("/admin/import").text

    assert 'class="section-head"' not in page and "<h3>" not in page


@pytest.mark.parametrize(
    ("tab", "words"),
    [
        # Prepare's (?) is beside it.
        ("prepare", ["Prepare", "?", "Scans the download folder and prepares its downloads for importing."]),
        # The Actions heading's (?) is beside Run…, since the tabs took
        # the heading's place.
        (
            "run",
            [
                "Run&hellip;",
                "?",
                "Imports the downloads that Prepare listed, and deletes each download once its pack is in "
                "the library. A run cannot be undone.",
            ],
        ),
    ],
)
def test_each_tab_s_button_has_its_mark_beside_it(client, tab, words):
    page = client.get(f"/admin/import/{tab}").text

    row = re.search(r'<div class="admin-actions" id="pipeline-actions">(.*?)</div>', page, re.S).group(1)
    assert re.findall(r">([^<>]+)</(?:button|a|span)>", row) == words
    assert "h3>Actions" not in page


def test_where_the_scan_reads_is_at_the_bottom_of_its_mark(client, config):
    """The Prints page's (?), an admin's."""
    page = client.get("/prints").text

    text = _help(page, "prints-help")
    assert text.endswith(
        f'<span class="help-para">Reading from <code>{config.stl_out_path}</code>, your libraries, because '
        'no print folder is set. To read another folder, add the folder under Printers on '
        '<a href="/admin/settings#setting-print-folders">Admin / Settings</a>.</span>'
    )
    assert _flat(page).count("Reading from") == 1
