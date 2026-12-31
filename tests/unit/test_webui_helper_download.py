"""Serving the built Windows helper, and the new calls it makes before it
is paired (architecture.md, "The helper"): `hello`, the library
samples, and a computer revoking itself.
"""

import html
import json
import logging
import re

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.webui import helper_dist, pairing
from omnichest3d.webui import routes_computers, routes_helper_api
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
from pathlib import Path

API = "/api/helper/v1"
DOWNLOAD = "/computers/helper/OmniChest3D-Helper.exe"


@pytest.fixture
def config(tmp_path):
    for d in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / d).mkdir(exist_ok=True)
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        yield c


@pytest.fixture
def conn(config, client):
    conn = library_db.connect(config.config_path)
    yield conn
    conn.close()


@pytest.fixture
def not_built(tmp_path, monkeypatch):
    """A checkout that has never run scripts/build-helper.sh. It has to
    be said out loud: this one has, whenever the tests run after a build.
    """
    empty = tmp_path / "unbuilt"
    empty.mkdir()
    monkeypatch.setattr(helper_dist, "HELPER_DIR", empty)
    return empty


@pytest.fixture
def built(tmp_path, monkeypatch):
    """A server that has built the helper."""
    directory = tmp_path / "shipped"
    directory.mkdir()
    (directory / helper_dist.PROGRAM_NAME).write_bytes(b"MZ" + b"\x00" * 2048)
    (directory / helper_dist.INFO_NAME).write_text(
        json.dumps(
            {
                "version": "0.0.1+abc1234",
                # A real-length hash, because the page shows it whole and
                # a test with "deadbeef" in it would not notice a
                # truncation.
                "sha256": "9f2c4d1b" * 8,
                "size": 2050,
                "built_at": "2026-09-17T12:00:00Z",
            }
        )
    )
    monkeypatch.setattr(helper_dist, "HELPER_DIR", directory)
    return directory


def _csrf(html):
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def _login(client, conn, name="owner", role="admin"):
    user_id = library_db.get_user_id_by_name(conn, name)
    if user_id is None:
        user_id = library_db.add_user(conn, name, role=role)
        library_db.set_user_password_hash(conn, user_id, hash_password("testpass123"))
    client.cookies.delete("omnichest_session")
    login = client.get("/login")
    client.post(
        "/login",
        data={"display_name": name, "password": "testpass123", "csrf_token": _csrf(login.text)},
        follow_redirects=False,
    )
    return user_id


def _pair(client, conn, user_id, name="DESKTOP-PC"):
    helper = TestClient(client.app)
    started = helper.post(f"{API}/pairings", json={"computer_name": name}).json()
    library_db.approve_computer_pairing(conn, pairing.normalize_user_code(started["user_code"]), user_id)
    paid = helper.post(f"{API}/pairings/poll", json={"device_code": started["device_code"]}).json()
    return paid["computer"]["id"], paid["api_key"]


def _auth(key):
    return {"Authorization": f"Bearer {key}"}


def _samples(client, key, config):
    """The samples of the configured library, which a helper names."""
    return TestClient(client.app).get(
        f"{API}/library/samples", params={"root": str(config.stl_out_path)}, headers=_auth(key)
    )


def _seed_pack(config, folder, files=("a.stl",)):
    conn = library_db.connect(config.config_path)
    dest = Path(config.stl_out_path) / folder
    dest.mkdir(parents=True)
    for name in files:
        (dest / name).write_bytes(b"solid stub")
    record = UnitRecord(
        unit_id=f"unit-{folder}",
        display_name=dest.name,
        kind="single_archive",
        sources=[f"/stl_dl/{dest.name}.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    conn.close()
    return pack_id


# --- hello ---------------------------------------------------------------


def test_hello_says_what_this_is_and_nothing_else(client):
    resp = client.get(f"{API}/hello")
    assert resp.status_code == 200
    assert resp.json() == {"service": "OmniChest 3D", "api": 1}
    assert "set-cookie" not in resp.headers


def test_hello_needs_no_key_but_gives_nothing_away(client, conn):
    _login(client, conn)
    _seed_pack(client.app.state.config, "Anime/Kanohira")
    body = TestClient(client.app).get(f"{API}/hello").text
    assert "Kanohira" not in body
    assert "stl_out" not in body


# --- library samples -----------------------------------------------------


def test_the_samples_are_folders_under_the_library_root(client, conn, config):
    user_id = _login(client, conn)
    _, key = _pair(client, conn, user_id)
    for folder in ("Anime/Kanohira", "Vehicles/1970 Chancellor RT", "_UNSORTED/Desktop Arcade"):
        _seed_pack(config, folder)

    resp = _samples(client, key, config)
    assert resp.status_code == 200
    body = resp.json()
    assert body["library_root"] == str(config.stl_out_path)
    got = {tuple(sample) for sample in body["samples"]}
    assert got == {
        ("Anime", "Kanohira"),
        ("Vehicles", "1970 Chancellor RT"),
        ("_UNSORTED", "Desktop Arcade"),
    }
    for sample in body["samples"]:
        assert Path(body["library_root"], *sample).is_dir()


def test_the_samples_respect_what_the_account_may_see(client, conn, config):
    admin_id = _login(client, conn)
    hidden = _seed_pack(config, "Anime/Hidden Pack")
    _seed_pack(config, "Anime/Open Pack")
    library_db.set_pack_hidden(conn, [hidden], hidden=True)

    _, admin_key = _pair(client, conn, admin_id, name="Admin PC")
    viewer_id = library_db.add_user(conn, "family", role="viewer")
    _, viewer_key = _pair(client, conn, viewer_id, name="Kids PC")

    admin_samples = _samples(client, admin_key, config).json()["samples"]
    viewer_samples = _samples(client, viewer_key, config).json()["samples"]
    assert ["Anime", "Hidden Pack"] in admin_samples
    assert ["Anime", "Hidden Pack"] not in viewer_samples
    assert ["Anime", "Open Pack"] in viewer_samples


def test_a_pack_recorded_under_another_library_root_is_skipped(client, conn, config, tmp_path):
    user_id = _login(client, conn)
    _, key = _pair(client, conn, user_id)
    _seed_pack(config, "Anime/Kanohira")
    elsewhere = _seed_pack(config, "Anime/Moved")
    with conn:
        conn.execute(
            "UPDATE packs SET stl_out_path = ? WHERE id = ?", (str(tmp_path / "old-library" / "Moved"), elsewhere)
        )

    samples = _samples(client, key, config).json()["samples"]
    assert samples == [["Anime", "Kanohira"]]


def test_there_are_never_more_samples_than_the_cap(client, conn, config, monkeypatch):
    monkeypatch.setattr(routes_helper_api, "LIBRARY_SAMPLES", 3)
    user_id = _login(client, conn)
    _, key = _pair(client, conn, user_id)
    for n in range(6):
        _seed_pack(config, f"Anime/Pack {n}")
    samples = _samples(client, key, config).json()["samples"]
    assert len(samples) == 3


def test_samples_need_a_key(client):
    assert TestClient(client.app).get(f"{API}/library/samples").status_code == 401


# --- a computer revoking itself ------------------------------------------


def test_a_computer_can_revoke_itself(client, conn):
    user_id = _login(client, conn)
    computer_id, key = _pair(client, conn, user_id)
    helper = TestClient(client.app)

    resp = helper.delete(f"{API}/computer", headers=_auth(key))
    assert resp.status_code == 204
    assert library_db.get_client_computer(conn, computer_id) is None
    assert helper.get(f"{API}/whoami", headers=_auth(key)).status_code == 401
    assert "DESKTOP-PC" not in client.get("/computers").text


def test_revoking_needs_that_computers_own_key(client, conn):
    user_id = _login(client, conn)
    computer_id, _ = _pair(client, conn, user_id)
    _, other_key = _pair(client, conn, user_id, name="Laptop")
    helper = TestClient(client.app)

    assert helper.delete(f"{API}/computer").status_code == 401
    # Another computer's key revokes itself, not this one.
    assert helper.delete(f"{API}/computer", headers=_auth(other_key)).status_code == 204
    assert library_db.get_client_computer(conn, computer_id) is not None


# --- the download --------------------------------------------------------


def test_the_helper_can_be_downloaded_when_it_has_been_built(client, conn, built):
    _login(client, conn)
    resp = client.get(DOWNLOAD)
    assert resp.status_code == 200
    assert resp.content.startswith(b"MZ")
    assert resp.headers["content-type"] == "application/octet-stream"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert "OmniChest3D-Helper.exe" in resp.headers["content-disposition"]


def test_the_download_needs_a_login(client, built):
    resp = client.get(DOWNLOAD, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/login?next=%2Fcomputers%2Fhelper%2FOmniChest3D-Helper.exe"


def test_a_server_that_has_not_built_the_helper_says_so(client, conn, not_built):
    _login(client, conn)
    assert client.get(DOWNLOAD).status_code == 404
    page = client.get("/computers").text
    assert "no helper built yet" in page
    assert DOWNLOAD not in page


def test_the_page_offers_the_helper_the_address_and_the_steps(client, conn, built):
    _login(client, conn)
    page = client.get("/computers").text
    assert DOWNLOAD in page
    assert "0.0.1+abc1234" in page
    assert 'data-copy-path="http://testserver"' in page
    assert "More info" in page  # the SmartScreen note


def test_the_page_shows_the_hash_whole_so_the_download_can_be_checked(client, conn, built):
    """The program is unsigned and fetched over plain HTTP, and the page
    tells the reader to click through SmartScreen for it - so the one
    check available has to be on the page. The hash was computed by the
    build script, written into helper.json, loaded by helper_dist, and
    shown nowhere."""
    _login(client, conn)

    page = client.get("/computers").text

    full = "9f2c4d1b" * 8
    assert full in page, "the hash must be shown in full - a truncated one cannot be compared"
    assert f'data-copy-path="{full}"' in page, "and copyable - one that cannot be copied will not be"
    assert "Get-FileHash" in page, "with the command that produces it on the other end"


def test_a_server_that_has_no_hash_for_its_helper_shows_none(client, conn, tmp_path, monkeypatch):
    """An older build wrote no hash. Better to say nothing than to show
    an empty box beside the word SHA-256."""
    directory = tmp_path / "hashless"
    directory.mkdir()
    (directory / helper_dist.PROGRAM_NAME).write_bytes(b"MZ" + b"\x00" * 2048)
    (directory / helper_dist.INFO_NAME).write_text(json.dumps({"version": "0.0.1+old"}))
    monkeypatch.setattr(helper_dist, "HELPER_DIR", directory)
    _login(client, conn)

    page = client.get("/computers").text

    assert DOWNLOAD in page
    assert "SHA-256" not in page


def test_a_helper_older_than_the_one_shipped_is_offered_an_update(
    client, conn, config, built, monkeypatch
):
    # /wait is the helper's long poll, and with no work queued it holds
    # the request for relay.WAIT_SECONDS - 25 s shipped. This test posts
    # twice only to report a version, so it waited out 50 s of nothing and
    # was the slowest test in the suite by a factor of four; under a
    # parallel run it set the floor for the whole suite. The relay tests
    # shorten it the same way.
    from omnichest3d.webui import relay as relay_mod

    monkeypatch.setattr(relay_mod, "WAIT_SECONDS", 0.05)
    user_id = _login(client, conn)
    _, key = _pair(client, conn, user_id)
    helper = TestClient(client.app)
    state = {
        "helper": {"version": "0.0.1+older", "platform": "windows", "kinds": ["open"]},
        "slicers": [],
        "libraries": [{"root": str(config.stl_out_path)}],
    }
    assert helper.post(f"{API}/wait", json=state, headers=_auth(key)).status_code == 200
    assert "update available (0.0.1+abc1234)" in client.get("/computers").text

    state["helper"]["version"] = "0.0.1+abc1234"
    assert helper.post(f"{API}/wait", json=state, headers=_auth(key)).status_code == 200
    assert "update available" not in client.get("/computers").text


def test_whoami_names_the_helper_this_server_ships(client, conn, built):
    user_id = _login(client, conn)
    _, key = _pair(client, conn, user_id)
    body = TestClient(client.app).get(f"{API}/whoami", headers=_auth(key)).json()
    # With its build time, which orders two builds of one version.
    assert body["helper"] == {
        "version": "0.0.1+abc1234",
        "built_at": "2026-09-17T12:00:00Z",
        # What a helper fetching its own update holds the download to.
        "size": 2050,
        "sha256": "9f2c4d1b" * 8,
    }


def test_whoami_says_so_when_no_helper_is_built(client, conn, not_built):
    user_id = _login(client, conn)
    _, key = _pair(client, conn, user_id)
    body = TestClient(client.app).get(f"{API}/whoami", headers=_auth(key)).json()
    assert body["helper"] is None


def test_a_half_built_helper_is_not_offered(client, conn, tmp_path, monkeypatch):
    directory = tmp_path / "half"
    directory.mkdir()
    (directory / helper_dist.PROGRAM_NAME).write_bytes(b"MZ")
    monkeypatch.setattr(helper_dist, "HELPER_DIR", directory)
    _login(client, conn)
    assert client.get(DOWNLOAD).status_code == 404

    (directory / helper_dist.INFO_NAME).write_text("{}")
    assert helper_dist.shipped(directory=directory) is None
    assert client.get(DOWNLOAD).status_code == 404

    (directory / helper_dist.INFO_NAME).write_text(json.dumps({"version": "0.0.1+x"}))
    assert client.get(DOWNLOAD).status_code == 200


def test_the_download_route_name_matches_what_the_helper_is_called():
    # The page, the route and the installer all use this one name.
    assert DOWNLOAD.endswith(helper_dist.PROGRAM_NAME)
    assert routes_computers.download_helper is not None


# --- a helper per platform ------------

LINUX_DOWNLOAD = "/computers/helper/OmniChest3D-Helper"
LINUX_BROWSER = {"User-Agent": "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:157.0) Gecko/20100101 Firefox/157.0"}
WINDOWS_BROWSER = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/140.0"}


def _write_build(directory: Path, platform: str, version: str, sha: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / helper_dist.PROGRAM_NAMES[platform]).write_bytes(
        (b"MZ" if platform == "windows" else b"\x7fELF") + b"\x00" * 2048
    )
    (directory / helper_dist.INFO_NAME).write_text(
        json.dumps({"version": version, "sha256": sha, "size": 2050, "built_at": "2026-11-23T20:00:00Z"})
    )


@pytest.fixture
def built_both(tmp_path, monkeypatch):
    """A server that has built both, each in its platform's folder."""
    directory = tmp_path / "both"
    _write_build(directory / "windows", "windows", "0.1.1+aaaaaaa", "a1" * 32)
    _write_build(directory / "linux", "linux", "0.1.3+bbbbbbb", "b2" * 32)
    monkeypatch.setattr(helper_dist, "HELPER_DIR", directory)
    return directory


def test_the_linux_helper_is_downloaded_as_a_file_of_its_own(client, conn, built_both):
    _login(client, conn)
    resp = client.get(LINUX_DOWNLOAD)
    assert resp.status_code == 200
    assert resp.content.startswith(b"\x7fELF")
    assert resp.headers["content-type"] == "application/octet-stream"
    assert 'filename="OmniChest3D-Helper"' in resp.headers["content-disposition"]
    assert client.get(DOWNLOAD).content.startswith(b"MZ")


def test_a_server_without_a_linux_build_offers_only_windows(client, conn, built):
    """An old version's build, in the folder itself, is still its Windows
    helper."""
    _login(client, conn)
    assert client.get(LINUX_DOWNLOAD).status_code == 404
    page = client.get("/computers", headers=LINUX_BROWSER).text
    assert DOWNLOAD in page and LINUX_DOWNLOAD + '"' not in page
    assert "Download the helper for Windows" in page


def _notices_url(platform: str) -> str:
    return f"/computers/helper/{platform}/{helper_dist.NOTICES_NAME}"


def test_each_helper_s_licences_are_linked_beside_its_hash_and_read_as_text(client, conn, built_both):
    """Each helper holds modules whose licences ask that their notices go
    with a copy handed on, and neither the Computers page nor the build named
    one."""
    for platform in ("windows", "linux"):
        (built_both / platform / helper_dist.NOTICES_NAME).write_text(f"The {platform} helper's notices\n")
    _login(client, conn)

    page = client.get("/computers").text

    for platform in ("windows", "linux"):
        assert f'href="{_notices_url(platform)}">Licenses</a>' in page, platform
    resp = client.get(_notices_url("linux"))
    assert resp.status_code == 200 and resp.text == "The linux helper's notices\n"
    assert resp.headers["content-type"] == "text/plain; charset=utf-8"
    assert "attachment" not in resp.headers.get("content-disposition", "")
    assert resp.headers["x-content-type-options"] == "nosniff"


def test_a_build_from_before_the_licences_links_none(client, conn, built):
    _login(client, conn)

    assert "Licenses" not in client.get("/computers").text
    assert client.get(_notices_url("windows")).status_code == 404


def test_the_licences_ask_for_a_login_and_a_platform_built(client, conn, built_both):
    (built_both / "windows" / helper_dist.NOTICES_NAME).write_text("notices\n")

    resp = client.get(_notices_url("windows"), follow_redirects=False)

    assert resp.status_code == 303 and resp.headers["location"].startswith("/login")
    _login(client, conn)
    assert client.get(_notices_url("windows")).status_code == 200
    assert client.get(_notices_url("darwin")).status_code == 404
    assert client.get(_notices_url("amiga")).status_code == 404


def _tabs(page: str) -> list[tuple[str, bool]]:
    """The helper's tabs on the Computers page, in order, and whether each is
    the open one."""
    return [
        (label, selected == "true")
        for selected, label in re.findall(
            r'<button type="button" role="tab" class="helper-tab[^"]*"\s+id="helper-tab-\w+" '
            r'aria-controls="helper-panel-\w+"\s+aria-selected="(\w+)"[^>]*>([^<]*)</button>',
            page,
        )
    ]


def _shown(page: str, platform: str) -> bool:
    """Whether a platform's panel is the open one, the rest unseen in
    their place."""
    found = re.search(rf'<div class="helper-panel( is-open)?" role="tabpanel"\s+id="helper-panel-{platform}"', page)
    assert found, platform
    return bool(found.group(1))


def test_a_linux_browser_has_the_linux_tab_open_with_its_own_steps(client, conn, built_both):
    _login(client, conn)
    page = client.get("/computers", headers=LINUX_BROWSER).text
    # A tab each, in the same order on every computer, this one's open
    # and the other's download hidden under its tab, not folded away.
    assert _tabs(page) == [("Windows", False), ("Linux", True)]
    assert _shown(page, "linux") and not _shown(page, "windows")
    assert "<summary>The helper for" not in page
    assert "chmod +x OmniChest3D-Helper" in page and "Executable as Program" in page
    assert "sha256sum OmniChest3D-Helper" in page and "b2" * 32 in page
    assert "GNOME and KDE Plasma" in page


def test_a_windows_browser_has_the_windows_tab_open(client, conn, built_both):
    _login(client, conn)
    page = client.get("/computers", headers=WINDOWS_BROWSER).text
    assert _tabs(page) == [("Windows", True), ("Linux", False)]
    assert _shown(page, "windows") and not _shown(page, "linux")
    # Only the open tab is reached with Tab; Left and Right move between them.
    assert re.search(r'id="helper-tab-linux"[^>]*tabindex="-1"', page)
    assert not re.search(r'id="helper-tab-windows"[^>]*tabindex', page)
    assert "Get-FileHash" in page and "More info" in page


def test_a_browser_on_a_platform_with_no_build_has_the_first_tab_open(client, conn, built_both):
    _login(client, conn)
    page = client.get("/computers", headers=MAC_BROWSER).text
    assert _tabs(page) == [("Windows", True), ("Linux", False)]


def test_a_server_with_one_helper_shows_it_with_no_tabs(client, conn, built):
    _login(client, conn)
    page = client.get("/computers", headers=LINUX_BROWSER).text
    assert "Download the helper for Windows" in page
    assert 'class="helper-tabs"' not in page and 'class="helper-panel"' not in page


def _help(page: str, help_id: str) -> str:
    found = re.findall(
        rf'aria-describedby="{help_id}">\?</button>'
        rf'<span class="help-text" id="{help_id}" role="tooltip">(.*?)</span></span>',
        page,
        re.S,
    )
    assert len(found) == 1, help_id
    return " ".join(found[0].split())


@pytest.mark.parametrize("browser", [WINDOWS_BROWSER, LINUX_BROWSER], ids=["windows", "linux"])
def test_how_to_check_and_what_to_expect_are_behind_marks(client, conn, built_both, browser):
    """The hash's check goes behind a (?) beside Copy, the paragraph under
    the steps behind one beside the size, for each platform's download,
    those under the tabs not open too."""
    _login(client, conn)
    page = client.get("/computers", headers=browser).text
    flat = " ".join(page.split())

    assert "Check it in PowerShell with <code>Get-FileHash .\\OmniChest3D-Helper.exe</code>." in _help(
        page, "helper-check-windows"
    )
    assert "Check it in a terminal with <code>sha256sum OmniChest3D-Helper</code>." in _help(page, "helper-check-linux")
    assert '"Windows protected your PC"' in _help(page, "helper-about-windows")
    assert "Ubuntu's GNOME and KDE Plasma desktops" in _help(page, "helper-about-linux")
    for platform, sha in (("windows", "a1" * 32), ("linux", "b2" * 32)):
        # Beside Copy, and beside the size, as nothing else is.
        assert re.search(
            rf'data-copy-path="{sha}">Copy</button><span class="help">\s*<button[^>]*'
            rf'aria-describedby="helper-check-{platform}"',
            page,
        )
        assert re.search(rf' MB</span><span class="help">\s*<button[^>]*aria-describedby="helper-about-{platform}"',
                         page)
    for words in ("Check it in PowerShell", "Check it in a terminal", "Your browser may warn",
                  "It sits in the top bar"):
        assert flat.count(words) == 1, words


# --- the Mac's ---------------------------

MAC_DOWNLOAD = "/computers/helper/OmniChest3D-Helper-Mac.zip"
MAC_BROWSER = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/27.2 Safari/605.1.15"
}
MAC_SHA = "c3" * 32


@pytest.fixture
def built_all(built_both):
    """A server that has built all three, the Mac's an app in a zip."""
    directory = built_both / "darwin"
    directory.mkdir()
    (directory / "OmniChest3D-Helper-Mac.zip").write_bytes(b"PK\x03\x04" + b"\x00" * 2048)
    (directory / helper_dist.INFO_NAME).write_text(
        json.dumps({"version": "0.1.4+ccccccc", "sha256": MAC_SHA, "size": 2052, "built_at": "2026-11-29T20:00:00Z"})
    )
    return built_both


def test_the_mac_helper_is_downloaded_with_no_login(client, conn, built_all):
    """The Terminal command fetches it with curl, which has no session.
    The other two still ask for one."""
    resp = client.get(MAC_DOWNLOAD)
    assert resp.status_code == 200
    assert resp.content.startswith(b"PK\x03\x04")
    assert resp.headers["content-type"] == "application/zip"
    assert 'filename="OmniChest3D-Helper-Mac.zip"' in resp.headers["content-disposition"]
    assert client.get(DOWNLOAD, follow_redirects=False).status_code != 200
    assert client.get(LINUX_DOWNLOAD, follow_redirects=False).status_code != 200


def test_a_server_without_a_mac_build_says_so(client, conn, built_both):
    assert client.get(MAC_DOWNLOAD).status_code == 404
    _login(client, conn)
    page = client.get("/computers", headers=MAC_BROWSER).text
    assert "Download the helper for Windows" in page and "for Mac" not in page


def test_a_mac_browser_has_the_mac_tab_open_with_its_steps_and_command(client, conn, built_all):
    _login(client, conn)
    page = client.get("/computers", headers=MAC_BROWSER).text
    flat = " ".join(page.split())
    assert _tabs(page) == [("Windows", False), ("Linux", False), ("Mac", True)]
    assert _shown(page, "darwin") and not _shown(page, "windows") and not _shown(page, "linux")
    assert f'href="{MAC_DOWNLOAD}"' in page and MAC_SHA in page
    # The six steps, Done and Open Anyway named, the local network question
    # and the notifications question.
    for words in ("<em>Not Opened</em>", "press <em>Done</em>, not Return", "Privacy &amp; Security",
                  "press <em>Open Anyway</em> again, not Return", "find devices on local networks",
                  "When macOS asks about its notifications",
                  "point at the question and choose <em>Options</em> &rsaquo; <em>Allow</em>"):
        assert words in flat, words
    # The same zip, by curl, checked against the hash, unpacked and started. It
    # takes the place of steps 1 and 2 only, and Terminal may block its paste.
    assert "Or, in place of steps 1 and 2, paste this line into Terminal" in flat
    assert "If Terminal blocks the paste as possible malware, press <em>Paste Anyway</em>." in flat
    assert "skip macOS's warnings" not in flat
    command = html.unescape(re.search(r'id="helper-terminal-command">(.*?)</code>', page, re.S).group(1))
    assert command.startswith("d=$(mktemp -d) && curl -fsSL ")
    assert f"'http://testserver{MAC_DOWNLOAD}'" in command
    assert f"echo '{MAC_SHA}  '\"$d/h.zip\" | shasum -a 256 -c" in command
    assert command.endswith('ditto -x -k "$d/h.zip" "$d" && open "$d/OmniChest 3D Helper.app"')
    copied = re.search(r'id="helper-terminal-command">.*?</code>\s*<button[^>]*data-copy-path="([^"]*)"', page, re.S)
    assert html.unescape(copied.group(1)) == command
    about = _help(page, "helper-about-darwin")
    assert "Apple M" in about and "macOS 13 or later" in about and "macOS 27" in about and "Intel" in about
    assert "shasum -a 256 OmniChest3D-Helper-Mac.zip" in _help(page, "helper-check-darwin")


def test_only_the_mac_has_a_terminal_command(client, conn, built_both):
    _login(client, conn)
    assert "helper-terminal-command" not in client.get("/computers", headers=MAC_BROWSER).text


def test_a_mac_helper_is_answered_and_shown_as_a_mac(client, conn, config, built_all, monkeypatch):
    from omnichest3d.webui import relay as relay_mod

    monkeypatch.setattr(relay_mod, "WAIT_SECONDS", 0.05)
    user_id = _login(client, conn)
    _, key = _pair(client, conn, user_id)
    helper = TestClient(client.app)
    agent = {"User-Agent": "OmniChest3D-Helper/0.1.4+s3b (darwin)"}
    assert helper.get(f"{API}/whoami", headers={**_auth(key), **agent}).json()["helper"]["version"] == "0.1.4+ccccccc"
    state = {
        "helper": {"version": "0.1.4+s3b", "platform": "darwin", "built_at": "2026-11-29T10:00:00Z", "kinds": ["open"]},
        "slicers": [],
        "libraries": [{"root": str(config.stl_out_path)}],
    }
    answer = helper.post(f"{API}/wait", json=state, headers={**_auth(key), **agent})
    assert answer.status_code == 200 and answer.json()["helper"]["version"] == "0.1.4+ccccccc"
    page = client.get("/computers").text
    assert "version 0.1.4+s3b, Mac" in page and "update available (0.1.4+ccccccc)" in page


# --- a helper fetching its own update ----

MAC_AGENT = {"User-Agent": "OmniChest3D-Helper/0.1.4+s5a (darwin)"}


def test_a_paired_helper_fetches_its_own_platform_s_build_with_its_key(client, conn, built_all, caplog):
    user_id = _login(client, conn)
    computer_id, key = _pair(client, conn, user_id, name="macmini")
    helper = TestClient(client.app)
    with caplog.at_level(logging.INFO, logger="omnichest3d.webui.routes_helper_api"):
        resp = helper.get(f"{API}/download", headers={**_auth(key), **MAC_AGENT})
    assert resp.status_code == 200
    mac = built_all / "darwin" / "OmniChest3D-Helper-Mac.zip"
    assert resp.content == mac.read_bytes()
    assert resp.headers["content-type"] == "application/zip"
    assert resp.headers["cache-control"] == "no-store"
    assert f"computer 'macmini' (id {computer_id}) of owner fetched helper 0.1.4+ccccccc (darwin)" in caplog.text
    # The size and hash it is held to are the ones every wait states.
    offered = helper.get(f"{API}/whoami", headers={**_auth(key), **MAC_AGENT}).json()["helper"]
    assert offered["size"] == len(resp.content) == 2052 and offered["sha256"] == MAC_SHA
    # Each helper gets its own platform's, and one naming none Windows'.
    for agent, magic in (
        ("OmniChest3D-Helper/0.1.3+x (linux)", b"\x7fELF"),
        ("OmniChest3D-Helper/0.1.1+x (windows)", b"MZ"),
        ("OmniChest3D-Helper/0.1.1+x", b"MZ"),
    ):
        got = helper.get(f"{API}/download", headers={**_auth(key), "User-Agent": agent})
        assert got.status_code == 200 and got.content.startswith(magic), agent
        assert got.headers["content-type"] == "application/octet-stream"


def test_only_a_paired_helper_may_fetch_an_update(client, conn, built_all):
    helper = TestClient(client.app)
    for headers in ({}, {"Authorization": "Bearer not-a-key"}):
        resp = helper.get(f"{API}/download", headers={**headers, **MAC_AGENT})
        assert resp.status_code == 401 and resp.headers["www-authenticate"] == "Bearer"
    # A browser's session is not a key.
    _login(client, conn)
    assert client.get(f"{API}/download", headers=MAC_AGENT).status_code == 401


def test_a_server_with_no_build_for_the_platform_says_so(client, conn, built_both):
    user_id = _login(client, conn)
    _, key = _pair(client, conn, user_id)
    resp = TestClient(client.app).get(f"{API}/download", headers={**_auth(key), **MAC_AGENT})
    assert resp.status_code == 404
    assert resp.json()["detail"] == "This server has no helper built for Mac."


def test_whoami_names_the_build_for_the_helper_s_own_platform(client, conn, built_both):
    """A helper names its platform in its User-Agent; one that names none,
    every Windows build from before, is answered with Windows'."""
    user_id = _login(client, conn)
    _, key = _pair(client, conn, user_id)
    helper = TestClient(client.app)
    for agent, version in (
        ("OmniChest3D-Helper/0.1.0+linux-s4dev6 (linux)", "0.1.3+bbbbbbb"),
        ("OmniChest3D-Helper/0.1.1+f593021 (windows)", "0.1.1+aaaaaaa"),
        ("OmniChest3D-Helper/0.1.1+f593021", "0.1.1+aaaaaaa"),
    ):
        body = helper.get(f"{API}/whoami", headers={**_auth(key), "User-Agent": agent}).json()
        assert body["helper"]["version"] == version, agent


def test_a_computer_is_offered_its_own_platform_s_update(client, conn, config, built_both, monkeypatch):
    from omnichest3d.webui import relay as relay_mod

    monkeypatch.setattr(relay_mod, "WAIT_SECONDS", 0.05)
    user_id = _login(client, conn)
    _, key = _pair(client, conn, user_id)
    helper = TestClient(client.app)
    state = {
        "helper": {"version": "0.1.1+aaaaaaa", "platform": "linux", "kinds": ["open"]},
        "slicers": [],
        "libraries": [{"root": str(config.stl_out_path)}],
    }
    # The Windows build's version, from a Linux helper: not the Linux build's.
    assert helper.post(f"{API}/wait", json=state, headers=_auth(key)).status_code == 200
    page = client.get("/computers").text
    assert "update available (0.1.3+bbbbbbb)" in page and "version 0.1.1+aaaaaaa, Linux" in page

    state["helper"]["version"] = "0.1.3+bbbbbbb"
    assert helper.post(f"{API}/wait", json=state, headers=_auth(key)).status_code == 200
    assert "update available" not in client.get("/computers").text


@pytest.mark.parametrize(
    ("agent", "platform"),
    [
        ("OmniChest3D-Helper/0.1.3+abc (linux)", "linux"),
        ("OmniChest3D-Helper/0.1.4+abc (darwin)", "darwin"),
        ("OmniChest3D-Helper/0.1.1+abc (windows)", "windows"),
        ("OmniChest3D-Helper/0.1.1+abc", "windows"),
        ("OmniChest3D-Helper/0.1.1+abc (plan9)", "windows"),
        ("", "windows"),
        (None, "windows"),
    ],
)
def test_a_helper_s_platform_is_read_from_its_user_agent(agent, platform):
    assert helper_dist.helper_platform(agent) == platform


@pytest.mark.parametrize(
    ("agent", "platform"),
    [
        (LINUX_BROWSER["User-Agent"], "linux"),
        (WINDOWS_BROWSER["User-Agent"], "windows"),
        ("Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 Chrome/140.0 Mobile", "windows"),
        # Safari says Intel on every Mac, Apple Silicon too.
        ("Mozilla/5.0 (Macintosh; Intel Mac OS X 15_0) AppleWebKit/605.1.15", "darwin"),
        (None, "windows"),
    ],
)
def test_a_browser_s_platform_decides_which_download_comes_first(agent, platform):
    assert helper_dist.browser_platform(agent) == platform


# --- which helper is older ---


@pytest.mark.parametrize(
    ("version", "built_at", "offered", "offered_at", "older"),
    [
        # The number decides, as numbers: 0.1.10 is after 0.1.9.
        ("0.1.0+x", "", "0.1.1+y", "", True),
        ("0.1.3+x", "", "0.1.1+y", "", False),
        ("0.1.9+x", "", "0.1.10+y", "", True),
        ("0.1.10+x", "", "0.1.9+y", "", False),
        # An emergency patch is ahead of its release.
        ("0.1.1.1+x", "", "0.1.1+y", "", False),
        # One build is not older than itself.
        ("0.1.1+886f54a", "", "0.1.1+886f54a", "2026-11-23T22:19:50Z", False),
        # At one number, the later build time, when both are known...
        ("0.1.1+x", "2026-11-23T00:00:00Z", "0.1.1+y", "2026-11-24T00:00:00Z", True),
        ("0.1.1+x", "2026-11-25T00:00:00Z", "0.1.1+y", "2026-11-24T00:00:00Z", False),
        # ...one build under two names, at one time, is not...
        ("0.1.1+x", "2026-11-24T00:00:00Z", "0.1.1+y", "2026-11-24T00:00:00Z", False),
        ("0.1.3+50cecd0-dirty", "2026-11-23T22:06:59Z", "0.1.3+f833d4b", "2026-11-23T22:26:21Z", True),
        # ...and an old helper, which sends no time, is older when it is
        # another build.
        ("0.1.1+f593021", "", "0.1.1+886f54a", "2026-11-23T22:19:50Z", True),
        ("0.1.1+x", "not a time", "0.1.1+y", "2026-11-24T00:00:00Z", True),
        # A build from a checkout, and a helper that said nothing.
        ("dev", "", "0.1.1+y", "", True),
        ("", "", "0.1.1+y", "", False),
    ],
)
def test_a_helper_is_older_by_the_installer_s_own_rule(version, built_at, offered, offered_at, older):
    build = helper_dist.Shipped(
        platform="windows", path=Path("x"), version=offered, size_bytes=1, sha256="", built_at=offered_at
    )
    assert helper_dist.is_older(version, built_at, build) is older
