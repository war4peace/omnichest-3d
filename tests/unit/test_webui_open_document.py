"""Open beside a document: the request that the helper gets
(webui/routes_open_files.py). The document opens in the computer's default
program, so there is no menu, and the request names no program."""

from html import unescape
from pathlib import Path

import pytest

from omnichest3d import library_db
from omnichest3d.execution import content_index
from omnichest3d.webui.pack_file_tabs import DOCUMENTS
from tests.unit.test_webui_open_prints import client, config, conn  # noqa: F401
from tests.unit.test_webui_open_sliced import _listen
from tests.unit.test_webui_relay import (  # noqa: F401
    HTMX,
    _login_as,
    _pair,
    _request_id,
    _result,
    _seed_pack,
    _status,
    _token,
    short_waits,
)

KINDS = ["open", "identify", "show_file", "open_sliced", "open_document"]


@pytest.fixture
def pack(client, conn, config):  # noqa: F811
    files = ("Rover.stl", "Assembly.PDF", "docs/readme.txt", "docs/notes.md", "gcode/wheel.gcode")
    pack_id, _models = _seed_pack(config, files, "Vehicles/Rover")
    content_index.index_pack(conn, pack_id, Path(config.stl_out_path) / "Vehicles" / "Rover")
    return pack_id


@pytest.fixture
def computer(client, conn, config):  # noqa: F811
    _computer_id, key = _pair(client, conn, _login_as(client, conn))
    _listen(client, key, config, kinds=KINDS)
    return key


def _address(conn, pack_id, path) -> str:  # noqa: F811
    rows = library_db.list_files_of_kind(conn, pack_id, library_db.DOCUMENT_FILES)
    return next(file.address for file in DOCUMENTS.listed(pack_id, rows) if file.path == path)


def _open(client, address, headers=HTMX):  # noqa: F811
    return client.post(f"{address}/open", data={"csrf_token": _token(client)}, headers=headers)


def test_the_tab_offers_open_only_to_an_account_with_a_computer(client, conn, pack):  # noqa: F811
    user_id = _login_as(client, conn)
    page = client.get(f"/packs/{pack}", params={"tab": "documents"}).text
    assert '/open"' not in page and "<th>Download</th>" in page

    _pair(client, conn, user_id)
    page = client.get(f"/packs/{pack}", params={"tab": "documents"}).text
    assert page.count('/open" ') == 3 and "<th>Open / download</th>" in page
    assert ">Open</button>" in page and "Open&hellip;" not in page, "no menu: there is nothing to choose"
    assert 'id="open-status"' in page, "where the answer lands"


@pytest.mark.parametrize(
    ("path", "ending"), [("Assembly.PDF", "pdf"), ("docs/readme.txt", "txt"), ("docs/notes.md", "md")]
)
def test_a_document_is_opened_end_to_end(client, conn, config, pack, computer, path, ending):  # noqa: F811
    sent = _open(client, _address(conn, pack, path))
    assert "Waiting for DESKTOP-PC" in sent.text
    request = _listen(client, computer, config, kinds=KINDS)[0]
    assert {name: request.get(name) for name in ("kind", "slicer", "file", "library_root", "path")} == {
        "kind": "open_document",
        "slicer": None,
        "file": {"name": Path(path).name, "format": ending, "size_bytes": len(b"solid stub")},
        "library_root": str(config.stl_out_path),
        "path": ["Vehicles", "Rover", *path.split("/")],
    }
    _result(client, computer, request["id"], ok=True)
    answer = _status(client, _request_id(sent.text)).text
    assert f"Opened {Path(path).name} on DESKTOP-PC." in answer


@pytest.mark.parametrize(
    ("error", "says"),
    [
        ("unsupported_format", "its helper does not open this kind of file"),
        ("launch_failed", "no program opened the file"),
        ("not_found", "the file is not where its helper looked"),
        ("share_closed", "its library's share is not open there, and its helper offers to open it"),
    ],
)
def test_a_failure_names_no_slicer(client, conn, config, pack, computer, error, says):  # noqa: F811
    sent = _open(client, _address(conn, pack, "docs/notes.md"))
    _result(client, computer, _listen(client, computer, config, kinds=KINDS)[0]["id"], ok=False, error=error)
    answer = unescape(_status(client, _request_id(sent.text)).text)
    assert f"DESKTOP-PC could not open notes.md: {says}." in answer


def test_every_refusal_is_a_sentence_before_any_computer_is_asked(client, conn, config, pack, computer):  # noqa: F811
    address = _address(conn, pack, "docs/readme.txt")
    _listen(client, computer, config, kinds=KINDS, libraries=[])
    assert "helper has no folder set for this library." in _open(client, address).text
    # A helper from before documents, 0.2.3's first build among them.
    _listen(client, computer, config, kinds=KINDS[:-1])
    assert "helper cannot do this yet. Is it up to date?" in _open(client, address).text
    _listen(client, computer, config, kinds=KINDS)
    (Path(config.stl_out_path) / "Vehicles/Rover/docs/readme.txt").unlink()
    assert "This file is missing on the server, so there is nothing to open." in _open(client, address).text
    assert _listen(client, computer, config, kinds=KINDS) == []


def test_without_javascript_the_answer_is_a_page(client, conn, pack, computer):  # noqa: F811
    page = _open(client, _address(conn, pack, "docs/readme.txt"), headers={}).text
    assert "<html" in page and f'href="/packs/{pack}?tab=documents"' in page


def test_only_a_document_of_the_pack_is_opened(client, conn, pack, computer):  # noqa: F811
    """A key names a file of its own tab: a sliced file has none here. And a
    document of a hidden pack is no document to a viewer."""
    address = _address(conn, pack, "docs/readme.txt")
    sliced = client.get(f"/packs/{pack}", params={"tab": "sliced"}).text
    key = sliced.split('name="ids"', 1)[1].split('value="', 1)[1].split('"', 1)[0]
    assert _open(client, f"/packs/{pack}/documents/{key}").status_code == 404
    assert _open(client, f"/packs/{pack}/documents/0123456789abcdef").status_code == 404
    library_db.set_pack_hidden(conn, [pack], hidden=True)
    _login_as(client, conn, "viewer", role="viewer")
    assert _open(client, address).status_code == 404
