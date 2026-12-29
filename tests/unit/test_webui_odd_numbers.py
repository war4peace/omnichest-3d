"""A number past SQLite's largest, typed into an address or a form.

A route takes a number as a Python int, which has no upper end, and
SQLite stops at 2**63 - 1. Such a number would raise OverflowError out
of the first statement it reaches, and answer *Internal Server Error*
with a traceback in the log. It answers 404, as a number no row has does
(webui/errors.py, `number_no_row_has`); a list's page past the end is
drawn empty, as any page past the end is (deps.page_number).
"""

import re
import typing

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.webui import route_audit
from omnichest3d.webui.app import create_app

#: Past SQLite's largest INTEGER, at each end, and far past it.
_PAST_SQLITE = (str(2**63), str(-(2**63) - 1), "9" * 30)


@pytest.fixture
def config(tmp_path):
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


def _csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


@pytest.fixture
def client(config):
    """The admin, signed in, on a client that hands back a 500 rather
    than raising it, so that one test can list every route that answers
    one."""
    with TestClient(create_app(config), raise_server_exceptions=False) as client:
        r = client.get("/setup")
        client.post(
            "/setup",
            data={"display_name": "owner", "password": "testpass123", "confirm_password": "testpass123",
                  "csrf_token": _csrf(r.text)},
            follow_redirects=False,
        )
        yield client


def _seed(config, tmp_path) -> tuple[int, int]:
    """One pack of one model, so that an address naming both reaches its
    second number: /packs/1/models/<past SQLite>/view asks for the model
    only once pack 1 is found."""
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = tmp_path / "stl_out" / "_UNSORTED" / "Pack One"
    dest.mkdir(parents=True)
    (dest / "model.stl").write_bytes(b"solid cube\nendsolid cube\n")
    record = UnitRecord(
        unit_id="unit-1", display_name="Pack One", kind="single_archive", sources=["/stl_dl/x.zip"],
        destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    model_id = library_db.list_models(conn, pack_id)[0]["id"]
    conn.close()
    return pack_id, model_id


def _takes_a_number(annotation) -> bool:
    if annotation is bool:
        return False
    if annotation is int:
        return True
    return any(_takes_a_number(arg) for arg in typing.get_args(annotation))


def _numbers(dependant, kind: str, found: set[str]) -> set[str]:
    """The names of the integer parameters of one kind ("path_params",
    "query_params") a route takes, its dependencies' included."""
    for field in getattr(dependant, kind):
        if _takes_a_number(field.field_info.annotation):
            found.add(field.alias)
    for sub in dependant.dependencies:
        _numbers(sub, kind, found)
    return found


def _address(path: str, name: str, odd: str) -> str:
    """A route's path with `odd` for its parameter `name` and 1 for the
    others."""
    return re.sub(r"\{([^}:]+)[^}]*\}", lambda m: odd if m.group(1) == name else "1", path)


def test_no_get_route_answers_500_to_a_number_past_sqlites_largest(client, config, tmp_path):
    """Every GET route, asked with a number past SQLite's largest in each
    integer's place in turn, path and query, the rest 1: no answer of
    500. Walked, as the route audit is, so that a route added later is
    asked too."""
    assert _seed(config, tmp_path) == (1, 1)
    failed, asked = [], set()
    for route in route_audit.declared(client.app):
        if "GET" not in route.methods:
            continue
        in_path = _numbers(route.dependant, "path_params", set())
        in_query = _numbers(route.dependant, "query_params", set())
        plain = re.sub(r"\{[^}]+\}", "1", route.path)
        for odd in _PAST_SQLITE:
            addresses = [(name, _address(route.path, name, odd)) for name in in_path]
            addresses += [(name, f"{plain}?{name}={odd}") for name in in_query]
            for name, address in addresses:
                asked.add((route.path, name))
                r = client.get(address, follow_redirects=False)
                if r.status_code >= 500:
                    failed.append(f"{address}: {r.status_code}")
    assert failed == []
    # Not a walk of nothing: these are among those asked.
    assert {
        ("/packs/{pack_id}", "pack_id"),
        ("/packs", "page"),
        ("/thumbnails/{model_id}", "model_id"),
        ("/packs/{pack_id}/models/{model_id}/view", "model_id"),
    } <= asked


def test_a_number_past_sqlites_largest_answers_as_a_number_no_row_has(client, config, tmp_path):
    _seed(config, tmp_path)
    none = client.get("/packs/999999")
    assert none.status_code == 404
    for odd in _PAST_SQLITE:
        for address in (f"/packs/{odd}", f"/thumbnails/{odd}", f"/packs/1/models/{odd}/view"):
            past = client.get(address)
            assert (past.status_code, past.headers["content-type"]) == (404, none.headers["content-type"])

    # A press too, with the number in its address or in its form.
    token = _csrf(client.get("/packs").text)
    renamed = client.post(f"/tags/{2**63}/rename", data={"csrf_token": token, "name": "x"})
    assert renamed.status_code == 404
    favorite = client.post(
        "/packs/bulk/favorite",
        data={"csrf_token": token, "ids": [str(2**63)], "back": "/packs"},
        follow_redirects=False,
    )
    assert favorite.status_code == 404


def test_a_page_past_sqlites_largest_is_drawn_empty_as_any_page_past_the_end(client, config, tmp_path):
    """A page number names no row: page 10**30 is past the end, as page
    99999 is, and is drawn as it is, empty, rather than answered 404."""
    _seed(config, tmp_path)
    pack, model = 'href="/packs/1"', "model.stl"

    def drawn(address: str, page: str) -> str:
        r = client.get(f"{address}?page={page}")
        assert r.status_code == 200, (address, page)
        return r.text

    # Below the first, as page 0 is, a page is the first.
    first = ("1", str(-(2**63) - 1))
    past_the_end = ("99999", str(2**63), "9" * 30)
    for view in ("grid", "list"):
        client.get(f"/packs?view={view}")  # the account's layout, kept
        for page in first:
            assert pack in drawn("/packs", page), (view, page)
        for page in past_the_end:
            assert pack not in drawn("/packs", page), (view, page)
    for page in first:
        assert model in drawn("/packs/1", page)
    for page in past_the_end:
        assert model not in drawn("/packs/1", page)
        drawn("/prints", page)


def test_another_overflow_is_still_a_fault(config):
    """Only sqlite3's own message answers 404: any other OverflowError
    is the tool's fault, and fails as one, with its traceback."""
    app = create_app(config)

    def far_too_far():
        return float(10**400)

    app.add_api_route("/far-too-far", far_too_far)
    with TestClient(app) as client, pytest.raises(OverflowError, match="too large to convert to float"):
        client.get("/far-too-far")
