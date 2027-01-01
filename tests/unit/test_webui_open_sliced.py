"""Open... on a file that is already sliced for a printer: its menu, and the
request that the helper gets (webui/routes_open_files.py). On the Sliced files
tab of a pack, and on the page of a print, whose file may be in no library."""

import re
from pathlib import Path

import pytest

from omnichest3d import library_db
from omnichest3d.constants import PRINT_FILE_EXTS
from omnichest3d.content_kinds import opened_as
from omnichest3d.execution import content_index
from omnichest3d.webui import relay as relay_mod
from tests.unit.test_webui_open_prints import _print, client, config, conn  # noqa: F401
from tests.unit.test_webui_relay import (  # noqa: F401
    HTMX,
    _helper,
    _login_as,
    _pair,
    _request_id,
    _result,
    _seed_pack,
    _state,
    _status,
    _token,
    short_waits,
)

KINDS = ["open", "identify", "show_file", "show_print", "open_sliced"]
PROGRAMS = [
    {
        "id": "prusaslicer",
        "name": "PrusaSlicer",
        "version": "2.9.7",
        "technologies": ["fdm"],
        "formats": ["stl", "3mf"],
    },
    {
        "id": "prusa-gcodeviewer",
        "name": "PrusaSlicer G-code Viewer",
        "version": "2.9.7",
        "technologies": ["fdm"],
        "formats": ["gcode", "bgcode"],
    },
    {
        "id": "bambustudio",
        "name": "Bambu Studio",
        "version": "2.9.1",
        "technologies": ["fdm"],
        "formats": ["3mf", "gcode"],
        "more_formats": ["gcode.3mf"],
    },
]


def _state_of(config, kinds=KINDS, programs=PROGRAMS, **changes):  # noqa: F811
    body = _state(config, slicers=programs, **changes)
    body["helper"]["kinds"] = kinds
    return body


def _listen(client, key, config, **changes):  # noqa: F811
    response = _helper(client).post(
        "/api/helper/v1/wait", json=_state_of(config, **changes), headers={"Authorization": f"Bearer {key}"}
    )
    assert response.status_code == 200, response.text
    return response.json()["requests"]


@pytest.fixture
def pack(client, conn, config):  # noqa: F811
    """A pack with sliced files, and the key of each by its path."""
    files = ("Rover.3mf", "gcode/wheel.gcode", "gcode/Rover_plate_1.gcode.3mf", "resin/seat.ctb")
    pack_id, _models = _seed_pack(config, files, "Vehicles/Rover")
    content_index.index_pack(conn, pack_id, Path(config.stl_out_path) / "Vehicles" / "Rover")
    return pack_id


@pytest.fixture
def computer(client, conn, config):  # noqa: F811
    user_id = _login_as(client, conn)
    computer_id, key = _pair(client, conn, user_id)
    _listen(client, key, config)
    return key


def _keys(client, pack_id) -> dict[str, str]:  # noqa: F811
    page = client.get(f"/packs/{pack_id}", params={"tab": "sliced"}).text
    return {
        re.search(rf'value="{key}" aria-label="Select ([^"]+)"', page).group(1): key
        for key in re.findall(r'name="ids"\s+value="([^"]+)"', page)
    }


def _address(client, pack_id, path) -> str:  # noqa: F811
    return f"/packs/{pack_id}/sliced/{_keys(client, pack_id)[path]}"


def _choices(html) -> list[str]:
    return re.findall(r'class="open-choice"[^>]*>([^<]+)</button>', html)


def _open(client, address, program, headers=HTMX):  # noqa: F811
    return client.post(
        f"{address}/open", data={"slicer": program, "csrf_token": _token(client)}, headers=headers
    )


def test_the_tab_offers_open_only_to_an_account_with_a_computer(client, conn, config, pack):  # noqa: F811
    user_id = _login_as(client, conn)
    page = client.get(f"/packs/{pack}", params={"tab": "sliced"}).text
    assert "Open&hellip;" not in page and "<th>Download</th>" in page

    _pair(client, conn, user_id)
    page = client.get(f"/packs/{pack}", params={"tab": "sliced"}).text
    assert page.count("/open-menu") == 2 * 3 and "<th>Open / download</th>" in page
    assert 'id="open-status"' in page, "where the answer lands"
    # The next chunk of the list draws the same rows.
    chunk = client.get(f"/packs/{pack}", params={"tab": "sliced", "chunk": 1}).text
    assert chunk.count("/open-menu") == 2 * 3


def test_the_menu_names_each_program_that_opens_the_format(client, config, pack, computer):  # noqa: F811
    for path, programs in {
        "gcode/wheel.gcode": ["PrusaSlicer G-code Viewer 2.9.7", "Bambu Studio 2.9.1", "Its folder"],
        # A program that opens a .3mf need not open a sliced plate.
        "gcode/Rover_plate_1.gcode.3mf": ["Bambu Studio 2.9.1", "Its folder"],
        "resin/seat.ctb": ["Its folder"],
    }.items():
        menu = client.get(f"{_address(client, pack, path)}/open-menu", headers=HTMX)
        assert menu.status_code == 200 and "<html" not in menu.text
        assert _choices(menu.text) == programs, path
        assert ("No program on DESKTOP-PC opens a .ctb file." in menu.text) == (path == "resin/seat.ctb")


def test_without_javascript_the_menu_is_a_page(client, pack, computer):  # noqa: F811
    page = client.get(f"{_address(client, pack, 'gcode/wheel.gcode')}/open-menu").text
    assert "<h2>Open wheel.gcode</h2>" in page and f'href="/packs/{pack}?tab=sliced"' in page
    assert "open-pop" not in page and _choices(page)[0] == "PrusaSlicer G-code Viewer 2.9.7"


def test_a_sliced_file_is_opened_end_to_end(client, config, pack, computer):  # noqa: F811
    sent = _open(client, _address(client, pack, "gcode/wheel.gcode"), "prusa-gcodeviewer")
    assert "Waiting for DESKTOP-PC" in sent.text
    request = _listen(client, computer, config)[0]
    assert {name: request[name] for name in ("kind", "slicer", "file", "library_root", "path")} == {
        "kind": "open_sliced",
        "slicer": "prusa-gcodeviewer",
        "file": {"name": "wheel.gcode", "format": "gcode", "size_bytes": len(b"solid stub")},
        "library_root": str(config.stl_out_path),
        "path": ["Vehicles", "Rover", "gcode", "wheel.gcode"],
    }
    _result(client, computer, request["id"], ok=True)
    answer = _status(client, _request_id(sent.text)).text
    assert "Opened wheel.gcode in PrusaSlicer G-code Viewer on DESKTOP-PC." in answer


def test_a_plate_is_sent_by_the_format_of_its_whole_ending(client, config, pack, computer):  # noqa: F811
    address = _address(client, pack, "gcode/Rover_plate_1.gcode.3mf")
    refused = _open(client, address, "prusaslicer").text
    assert "PrusaSlicer on DESKTOP-PC does not open .gcode.3mf files." in refused
    _open(client, address, "bambustudio")
    assert _listen(client, computer, config)[0]["file"]["format"] == "gcode.3mf"


def test_its_folder_shows_the_file_without_a_program(client, config, pack, computer):  # noqa: F811
    """Also on a helper from before sliced files, which knows the request."""
    address = _address(client, pack, "resin/seat.ctb")
    _listen(client, computer, config, kinds=["open", "show_file"])
    menu = client.get(f"{address}/open-menu", headers=HTMX).text
    assert "helper cannot do this yet. Is it up to date?" in menu

    sent = client.post(f"{address}/show", data={"csrf_token": _token(client)}, headers=HTMX)
    request = _listen(client, computer, config, kinds=["open", "show_file"])[0]
    assert request["kind"] == "show_file" and request["path"] == ["Vehicles", "Rover", "resin", "seat.ctb"]
    _result(client, computer, request["id"], ok=True)
    assert "Opened the folder of seat.ctb on DESKTOP-PC." in _status(client, _request_id(sent.text)).text


@pytest.mark.parametrize(
    ("error", "says"),
    [
        ("unsupported_format", "that program does not open this kind of file"),
        ("launch_failed", "the program did not start"),
        ("unknown_slicer", "its helper does not know that program"),
        ("not_mapped", "its helper has no folder set for the one the file is in"),
    ],
)
def test_a_failure_says_program_and_not_slicer(client, config, pack, computer, error, says):  # noqa: F811
    sent = _open(client, _address(client, pack, "gcode/wheel.gcode"), "prusa-gcodeviewer")
    _result(client, computer, _listen(client, computer, config)[0]["id"], ok=False, error=error)
    assert f"DESKTOP-PC could not open wheel.gcode: {says}." in _status(client, _request_id(sent.text)).text


def test_every_refusal_is_a_sentence_before_any_computer_is_asked(client, conn, config, pack, computer):  # noqa: F811
    address = _address(client, pack, "gcode/wheel.gcode")
    assert "did not report that program" in _open(client, address, "uvtools").text
    _listen(client, computer, config, libraries=[])
    assert "helper has no folder set for this library." in _open(client, address, "bambustudio").text
    _listen(client, computer, config, kinds=["open"])
    assert "helper cannot do this yet." in _open(client, address, "bambustudio").text
    _listen(client, computer, config)
    (Path(config.stl_out_path) / "Vehicles/Rover/gcode/wheel.gcode").unlink()
    gone = _open(client, address, "bambustudio").text
    assert "This file is missing on the server, so there is nothing to open." in gone
    assert _listen(client, computer, config) == []


def test_a_file_of_a_hidden_pack_is_no_file_to_a_viewer(client, conn, config, pack, computer):  # noqa: F811
    address = _address(client, pack, "gcode/wheel.gcode")
    assert client.get(f"/packs/{pack}/sliced/0123456789abcdef/open-menu").status_code == 404
    library_db.set_pack_hidden(conn, [pack], hidden=True)
    _login_as(client, conn, "viewer", role="viewer")
    assert client.get(f"{address}/open-menu").status_code == 404
    assert _open(client, address, "bambustudio").status_code == 404


def test_each_sliced_format_is_one_a_helper_may_report(client, conn, config, pack):  # noqa: F811
    """A program may open nearly all of them, as UVtools does, and a plate is a
    format of two words. What a server before 0.2.3 refuses the whole report
    for comes in a field of its own (helper/internal/protocol, PlainFormats)."""
    _user, key = _pair(client, conn, _login_as(client, conn))
    formats = sorted({opened_as(f"part.{ext}") for ext in PRINT_FILE_EXTS})
    plate = opened_as("part.gcode.3mf")
    assert len(formats) > 32 and plate == "gcode.3mf"
    one = {"id": "uvtools", "name": "UVtools", "version": "7.2.5", "technologies": ["resin"]}
    split = {"formats": formats[:32], "more_formats": [*formats[32:], plate, "a word of a later helper"]}
    assert _listen(client, key, config, programs=[{**one, **split}]) == []
    for path in ("gcode/wheel.gcode", "gcode/Rover_plate_1.gcode.3mf", "resin/seat.ctb"):
        menu = client.get(f"{_address(client, pack, path)}/open-menu", headers=HTMX).text
        assert _choices(menu) == ["UVtools 7.2.5", "Its folder"], path

    headers = {"Authorization": f"Bearer {key}"}
    for wrong in ([], ["gcode.3mf"], ["../x"], [".."], ["gcode 3mf"], [f"f{n}" for n in range(33)]):
        body = _state_of(config, programs=[{**one, "formats": wrong}])
        assert _helper(client).post("/api/helper/v1/wait", json=body, headers=headers).status_code == 422, wrong


def test_the_tab_lists_each_format_that_uvtools_opens():
    """The helper offers UVtools for the formats UVtools lists itself
    (helper/internal/slicers/recipes.go), and a file that the page does not
    list could not be opened."""
    recipes = (Path(__file__).parents[2] / "helper/internal/slicers/recipes.go").read_text(encoding="utf-8")
    listed = re.search(r"uvtoolsFormats = \[\]string\{(.*?)\}", recipes, re.DOTALL).group(1)
    formats = set(re.findall(r'"([^"]+)"', listed))
    assert len(formats) == 60 and formats <= PRINT_FILE_EXTS


# --- a print -----------------------------------------------------------


@pytest.fixture
def prints(conn, config):  # noqa: F811
    """A print in a print folder that is in no library."""
    folder = config.print_archive_paths[0]
    return folder, _print(conn, folder / "FDM" / "rose.gcode")


def test_a_print_is_opened_from_its_page(client, config, prints, computer):  # noqa: F811
    folder, print_id = prints
    page = client.get(f"/prints/{print_id}").text
    assert f'href="/prints/{print_id}/open-menu"' in page and "open-pop" in page, "the menu's script"

    menu = client.get(f"/prints/{print_id}/open-menu", headers=HTMX).text
    assert "helper has not found the print folder" in menu, "a print folder the helper does not know"
    _listen(client, computer, config, prints=[{"root": str(folder)}])
    menu = client.get(f"/prints/{print_id}/open-menu", headers=HTMX).text
    # No Its folder: the page has Open folder.
    assert _choices(menu) == ["PrusaSlicer G-code Viewer 2.9.7", "Bambu Studio 2.9.1"]

    assert "Waiting for DESKTOP-PC" in _open(client, f"/prints/{print_id}", "prusa-gcodeviewer").text
    request = _listen(client, computer, config, prints=[{"root": str(folder)}])[0]
    assert request["kind"] == relay_mod.KIND_OPEN_SLICED and request["library_root"] == str(folder)
    assert request["path"] == ["FDM", "rose.gcode"]


def test_a_print_whose_file_is_missing_says_so_in_its_menu(client, config, prints, computer):  # noqa: F811
    folder, print_id = prints
    (folder / "FDM" / "rose.gcode").unlink()
    menu = client.get(f"/prints/{print_id}/open-menu", headers=HTMX).text
    assert "missing on the server, so there is nothing to open." in menu and not _choices(menu)
    assert client.get("/prints/999/open-menu").status_code == 404
