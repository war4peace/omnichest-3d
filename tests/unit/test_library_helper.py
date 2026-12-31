"""The helper's server half with two libraries.

What the helper is told - every library, by root and label, in `whoami` and
in each wait's answer - what it may say back - a folder for each - and how
each open request names the library its pack is in. A helper from before
the list reports one library, and goes on working for that one. The Go
half is in helper/internal; tools/fake_helper.py drives both libraries end
to end.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_webui_relay import (
    API,
    HOME,
    HTMX,
    SLICERS,
    _helper,
    _login_as,
    _menu,
    _pair,
    _request_id,
    _token,
    short_waits,  # noqa: F401 - the module's autouse fixture, here too
)
from omnichest3d import library_db, library_folders, share_address
from omnichest3d.config import Config
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.webui.app import create_app


@pytest.fixture
def config(tmp_path):
    for d in ("stl_dl", "stl_tmp", "stl_lib", "Models", "config"):
        (tmp_path / d).mkdir()
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_lib",
        other_library_paths=(tmp_path / "Models",),
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


@pytest.fixture
def client(config):
    with TestClient(create_app(config), client=(HOME, 50000)) as c:
        yield c


@pytest.fixture
def conn(config, client):
    conn = library_db.connect(config.config_path)
    yield conn
    conn.close()


def _seed(config, library, folder, files=("Base.stl",)) -> tuple[int, dict[str, int]]:
    conn = library_db.connect(config.config_path)
    dest = library / folder
    dest.mkdir(parents=True)
    for name in files:
        (dest / name).write_bytes(b"solid stub")
    record = UnitRecord(
        unit_id=f"unit-{library.name}-{folder}",
        display_name=dest.name,
        kind="single_archive",
        sources=[f"/stl_dl/{dest.name}.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    models = {m["relative_path"]: m["id"] for m in library_db.list_models(conn, pack_id)}
    conn.close()
    return pack_id, models


def _state(*roots, legacy=None):
    body = {
        "helper": {
            "version": "0.2.0",
            "platform": "windows",
            "kinds": ["open", "identify", "open_folder", "open_models"],
        },
        "slicers": SLICERS,
        "libraries": [{"root": str(root)} for root in roots],
    }
    if legacy is not None:
        body = {**body, "libraries": [], "library": {"root": str(legacy)}}
    return body


def _wait(client, key, body):
    return _helper(client).post(f"{API}/wait", json=body, headers={"Authorization": f"Bearer {key}"})


@pytest.fixture
def two(client, conn, config):
    """The admin logged in, one computer paired, and a pack in each
    library."""
    user_id = _login_as(client, conn)
    _computer_id, key = _pair(client, conn, user_id)
    dev, dev_models = _seed(config, config.stl_out_path, "Cat/Elf")
    models, models_models = _seed(config, config.other_library_paths[0], "Fantasy/Dragon")
    return {
        "key": key,
        "dev": (dev, dev_models["Base.stl"]),
        "models": (models, models_models["Base.stl"]),
    }


def _open(client, pack_id, model_id):
    return client.post(
        f"/packs/{pack_id}/open/{model_id}",
        data={"slicer": "prusaslicer", "csrf_token": _token(client)},
        headers=HTMX,
    )


# --- what the helper is told ---


def test_whoami_and_every_wait_name_each_library_and_no_default(client, conn, config, two):
    stl_lib, models = str(config.stl_out_path), str(config.other_library_paths[0])
    libraries = [
        {"root": stl_lib, "label": "stl_lib", "share": None},
        {"root": models, "label": "Models", "share": None},
    ]

    who = _helper(client).get(f"{API}/whoami", headers={"Authorization": f"Bearer {two['key']}"}).json()
    answer = _wait(client, two["key"], _state(stl_lib, models)).json()

    assert who["server"]["libraries"] == libraries
    assert answer["libraries"] == libraries
    # The default library, which a helper from before the list knew alone,
    # is no longer named.
    assert "library_root" not in who["server"]
    assert "library_root" not in answer


def test_each_library_names_the_share_it_is_on_once_an_admin_sets_it(client, conn, config, two):
    """Every helper is told the share's address, which the Linux helper
    offers to open, and hears a change within one wait."""
    models = library_folders.folder(conn, 2)
    library_folders.set_share(conn, models, r"\\tower\Software")

    who = _helper(client).get(f"{API}/whoami", headers={"Authorization": f"Bearer {two['key']}"}).json()
    answer = _wait(client, two["key"], _state(str(config.stl_out_path))).json()

    assert [library["share"] for library in who["server"]["libraries"]] == [None, "smb://tower/Software"]
    assert [library["share"] for library in answer["libraries"]] == [None, "smb://tower/Software"]
    library_folders.set_share(conn, library_folders.folder(conn, 2), "")
    answer = _wait(client, two["key"], _state(str(config.stl_out_path))).json()
    assert [library["share"] for library in answer["libraries"]] == [None, None]


def test_a_library_with_no_address_typed_names_the_share_the_server_works_out(
    client, conn, config, two, monkeypatch, tmp_path
):
    """Nobody has to press anything. In a container the mount names the
    share, and the server is the one the helper reached; a name an admin
    typed for a library on that server is the name used for all."""
    stl_lib, models = config.stl_out_path, config.other_library_paths[0]
    table = tmp_path / "mountinfo"
    table.write_text(
        f"40 1 0:40 /stl_lib {stl_lib} rw - fuse.shfs shfs rw\n"
        f"41 1 0:40 /Software/3DPrinting/Models {models} rw - fuse.shfs shfs rw\n"
    )
    monkeypatch.setattr(share_address, "_MOUNTINFO", table)

    def told():
        who = _helper(client).get(f"{API}/whoami", headers={"Authorization": f"Bearer {two['key']}"}).json()
        answer = _wait(client, two["key"], _state(str(stl_lib))).json()
        assert who["server"]["libraries"] == answer["libraries"]
        return [library["share"] for library in answer["libraries"]]

    assert told() == ["smb://testserver/stl_lib", "smb://testserver/Software"]
    library_folders.set_share(conn, library_folders.folder(conn, 2), "smb://tower/Printing")
    assert told() == ["smb://tower/stl_lib", "smb://tower/Printing"]


def test_a_set_aside_library_is_not_offered(client, conn, config, two):
    conn.execute("UPDATE library_folders SET set_aside_at = '2026-10-04' WHERE id = 2")
    conn.commit()

    who = _helper(client).get(f"{API}/whoami", headers={"Authorization": f"Bearer {two['key']}"}).json()

    assert [library["label"] for library in who["server"]["libraries"]] == ["stl_lib"]


def test_samples_come_from_the_library_asked_for(client, config, two):
    def samples(**params):
        return _helper(client).get(
            f"{API}/library/samples", params=params, headers={"Authorization": f"Bearer {two['key']}"}
        )

    models = str(config.other_library_paths[0])

    assert samples(root=models).json() == {
        "library_root": models,
        "label": "Models",
        "samples": [["Fantasy", "Dragon"]],
    }
    assert samples(root="/nowhere").status_code == 404
    # A helper names the library: none is no longer read as the default.
    assert samples().status_code == 422


def test_a_wait_keeps_every_library_the_helper_has_a_folder_for(client, conn, config, two):
    stl_lib, models = str(config.stl_out_path), str(config.other_library_paths[0])

    # A helper up to 0.1.5 also sends one of them as `library`, not
    # read.
    _wait(client, two["key"], {**_state(stl_lib, models, models), "library": {"root": "/elsewhere"}})

    (computer,) = library_db.list_client_computers(conn)
    assert client.app.state.relay.link(computer["id"]).state.library_roots == (stl_lib, models)


def test_too_many_libraries_or_a_root_too_long_is_refused(client, config, two):
    assert _wait(client, two["key"], _state(*[f"/lib/{n}" for n in range(65)])).status_code == 422
    assert _wait(client, two["key"], _state("/" + "x" * 4096)).status_code == 422


# --- each request in its pack's library ---


def test_a_model_in_the_second_library_is_sent_under_that_library(client, config, two):
    _wait(client, two["key"], _state(config.stl_out_path, config.other_library_paths[0]))
    pack_id, model_id = two["models"]

    queued = _open(client, pack_id, model_id)
    (job,) = _wait(client, two["key"], _state(config.stl_out_path, config.other_library_paths[0])).json()["requests"]

    assert job["id"] == _request_id(queued.text)
    assert job["library_root"] == str(config.other_library_paths[0])
    assert job["path"] == ["Fantasy", "Dragon", "Base.stl"]


def test_a_folder_and_a_selection_in_the_second_library_are_sent_under_it(client, config, two):
    roots = (config.stl_out_path, config.other_library_paths[0])
    _wait(client, two["key"], _state(*roots))
    pack_id, model_id = two["models"]
    token = _token(client)

    client.post(f"/packs/{pack_id}/open-folder", data={"csrf_token": token}, headers=HTMX)
    client.post(
        f"/packs/{pack_id}/open-selected",
        data={"ids": [model_id], "slicer": "prusaslicer", "csrf_token": token},
        headers=HTMX,
    )
    folder, selection = _wait(client, two["key"], _state(*roots)).json()["requests"]

    assert (folder["library_root"], folder["path"]) == (str(roots[1]), ["Fantasy", "Dragon"])
    assert selection["library_root"] == str(roots[1])
    assert selection["models"][0]["path"] == ["Fantasy", "Dragon", "Base.stl"]


def test_a_helper_with_one_folder_is_refused_the_other_librarys_packs_by_name(client, config, two):
    _wait(client, two["key"], _state(config.stl_out_path))

    refused = _open(client, *two["models"])
    page = _menu(client, *two["models"]).text
    opened = _open(client, *two["dev"])

    assert "DESKTOP-PC&#39;s helper has no folder set for “Models”." in refused.text
    assert _wait(client, two["key"], _state(config.stl_out_path)).json()["requests"][0]["library_root"] == str(
        config.stl_out_path
    )
    assert "has no folder set for “Models”." in page
    assert "Waiting for DESKTOP-PC" in opened.text


def test_a_helper_from_before_the_list_has_no_folder_for_any_library(client, config, two):
    """The one `library` such a helper sends is no longer read. Every
    helper built sends the list."""
    _wait(client, two["key"], _state(legacy=config.stl_out_path))

    refused = _open(client, *two["dev"])

    assert "DESKTOP-PC&#39;s helper has no folder set for “stl_lib”." in refused.text


def test_with_one_library_the_sentence_says_this_library(tmp_path):
    for d in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / d).mkdir()
    config = Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )
    with TestClient(create_app(config), client=(HOME, 50000)) as client:
        conn = library_db.connect(config.config_path)
        try:
            _computer_id, key = _pair(client, conn, _login_as(client, conn))
            pack_id, models = _seed(config, config.stl_out_path, "Cat/Elf")
            _wait(client, key, _state("/somewhere/else"))
            refused = _open(client, pack_id, models["Base.stl"])
        finally:
            conn.close()

    assert "DESKTOP-PC&#39;s helper has no folder set for this library." in refused.text


# --- The Computers page ---


def test_my_computers_says_which_libraries_each_helper_has_a_folder_for(client, config, two):
    _wait(client, two["key"], _state(config.other_library_paths[0]))

    page = client.get("/computers").text

    assert "stl_lib:" in page and "no folder set" in page
    listed = page[page.index('<ul class="computer-libraries">') :]
    listed = listed[: listed.index("</ul>")]
    assert " ".join(listed.split()).count("folder set") == 2
    assert "Models: <span class=\"meta\">folder set</span>" in " ".join(listed.split())
