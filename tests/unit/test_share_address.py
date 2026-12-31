"""The share a library is on, as computers open it: the three spellings
taken and each refusal, the suggestion this server's own mount makes, the
box on Admin → Settings, and schema 78."""

import logging

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_library_settings import _conn, one  # noqa: F401 - a fixture
from tests.unit.test_webui_import import _csrf, _login_as_admin
from omnichest3d import library_db, library_folders, share_address
from omnichest3d.webui.app import create_app

# --- the address ---


@pytest.mark.parametrize(
    "typed",
    [
        "smb://tower/Software",
        "SMB://tower/Software",
        "//tower/Software",
        r"\\tower\Software",
        "smb://tower/Software/",
        r"\\tower\Software" + "\\",
        "  smb://tower/Software  ",
    ],
)
def test_each_spelling_is_kept_as_one_address(typed):
    assert share_address.parse(typed) == "smb://tower/Software"


def test_a_server_may_be_an_address_and_a_share_keeps_its_case_and_spaces():
    assert share_address.parse("//192.168.1.10/3D Prints$") == "smb://192.168.1.10/3D Prints$"


@pytest.mark.parametrize("typed", ["", "   "])
def test_an_empty_box_is_no_address(typed):
    assert share_address.parse(typed) is None


@pytest.mark.parametrize(
    ("typed", "said"),
    [
        ("tower/Software", "A share's address looks like smb://tower/Software."),
        ("https://tower/Software", "A share's address looks like smb://tower/Software."),
        ("smb://tower", "A share's address names a server and a share, such as smb://tower/Software."),
        ("smb://tower/", "A share's address names a server and a share, such as smb://tower/Software."),
        ("smb:///Software", "A share's address names a server and a share, such as smb://tower/Software."),
        ("smb://editor@tower/Software", "Leave the user name out: each computer's own sign-in says who opens it."),
        ("smb://tower:445/Software", "Leave the port out: smb://server/share."),
        ("smb://tow er/Software", "tow er is not a server's name or address."),
        ("smb://-tower/Software", "-tower is not a server's name or address."),
        (
            "smb://tower/Software/3DPrinting/Models",
            "Just the server and the share: the helper finds the library's folder inside the share itself.",
        ),
        ("smb://tower/" + "S" * 81, "A share's name is at most 80 characters."),
        ("smb://tower/Soft*ware", "Soft*ware is not a share's name."),
        ("smb://tower/Soft\tware", "Soft\tware is not a share's name."),
    ],
)
def test_anything_else_is_refused_with_a_sentence(typed, said):
    with pytest.raises(share_address.AddressRefused) as refused:
        share_address.parse(typed)
    assert str(refused.value) == said


# --- the suggestion ---


def _line(point: str, fstype: str, source: str, n: int = 40) -> str:
    """One line of /proc/self/mountinfo, as proc(5) writes it."""
    return f"{n} 1 0:{n} / {point} rw,relatime shared:{n} - {fstype} {source} rw"


MOUNTINFO = "\n".join(
    [
        _line("/", "ext4", "/dev/vda1", 1),
        _line("/mnt/nas/software", "cifs", "//tower/Software", 2),
        _line("/mnt/nas/shared", "nfs4", "tower:/mnt/user/Software", 3),
        _line("/mnt/nas/stl_lib", "nfs4", "tower:/mnt/user/stl_lib/sub", 4),
        _line("/mnt/other", "nfs4", "nas:/export/models", 5),
        _line("/mnt/sub", "cifs", "//nas/Media/3D", 6),
        _line(r"/mnt/with\040space", "cifs", "//nas/Two\\040Words", 7),
        _line("/mnt/nas/shared/inner", "ext4", "/dev/vdb1", 8),
    ]
)


@pytest.mark.parametrize(
    ("path", "suggested"),
    [
        # A CIFS mount names its share.
        ("/mnt/nas/software/3DPrinting/Models", "smb://tower/Software"),
        # An NFS mount of an Unraid user share names it too, from any
        # depth of the export.
        ("/mnt/nas/shared/3DPrinting/Models", "smb://tower/Software"),
        ("/mnt/nas/stl_lib", "smb://tower/stl_lib"),
        # A CIFS mount of a folder inside a share: the share.
        ("/mnt/sub/Prints", "smb://nas/Media"),
        ("/mnt/with space/x", "smb://nas/Two Words"),
        # Any other NFS export says nothing about an SMB share.
        ("/mnt/other/Models", None),
        # A local disk, and the deepest mount wins.
        ("/srv/models", None),
        ("/mnt/nas/shared/inner/Models", None),
        # A mount point's name that merely begins the same.
        ("/mnt/nas/sharedx/Models", None),
    ],
)
def test_the_suggestion_is_the_deepest_mount_that_names_a_share(path, suggested):
    assert share_address.suggested(path, MOUNTINFO) == suggested


@pytest.mark.parametrize(
    ("one_path", "other", "same"),
    [
        ("/srv/models", "/srv/more", True),
        ("/mnt/nas/shared/A", "/mnt/nas/shared/B/C", True),
        # Two mounts, of one server or inside each other.
        ("/mnt/nas/shared/A", "/mnt/nas/stl_lib", False),
        ("/mnt/nas/shared/A", "/mnt/nas/shared/inner/B", False),
        ("/srv/models", "/mnt/nas/shared/A", False),
    ],
)
def test_one_mount_is_what_a_rename_can_cross(monkeypatch, one_path, other, same):
    monkeypatch.setattr(share_address, "_read_mountinfo", lambda: MOUNTINFO)
    assert share_address.one_mount(one_path, other) is same
    monkeypatch.setattr(share_address, "_read_mountinfo", lambda: None)
    assert share_address.one_mount(one_path, other) is False


def test_no_mount_table_means_no_suggestion(monkeypatch, tmp_path):
    monkeypatch.setattr(share_address, "_MOUNTINFO", tmp_path / "absent")
    assert share_address.suggested("/mnt/nas/software/Models") is None


# --- saved for a library ---


def test_an_address_is_saved_logged_and_cleared(one, caplog):  # noqa: F811
    conn = _conn(one)
    try:
        library = library_folders.folder(conn, 1)
        assert library.share_address is None
        with caplog.at_level(logging.INFO, logger="omnichest3d.library_folders"):
            assert library_folders.set_share(conn, library, "//tower/stl_lib") == "smb://tower/stl_lib"
            library = library_folders.folder(conn, 1)
            # The same address again is no change, and is not logged.
            library_folders.set_share(conn, library, "smb://tower/stl_lib/")
            with pytest.raises(library_folders.LibraryRefused, match="Leave the port out"):
                library_folders.set_share(conn, library, "smb://tower:445/stl_lib")
            assert library_folders.folder(conn, 1).share_address == "smb://tower/stl_lib"
            assert library_folders.set_share(conn, library, "") is None
        assert library_folders.folder(conn, 1).share_address is None
        logged = [r.getMessage() for r in caplog.records if "the share of the library" in r.getMessage()]
        assert logged == [
            "the share of the library stl_lib is now smb://tower/stl_lib, was none",
            "the share of the library stl_lib is now none, was smb://tower/stl_lib",
        ]
    finally:
        conn.close()


def test_schema_78_gives_every_library_an_empty_share(one):  # noqa: F811
    conn = _conn(one)
    try:
        conn.execute("ALTER TABLE library_folders DROP COLUMN share_address")
        conn.execute("PRAGMA user_version = 77")
        conn.commit()

        library_db.initialize_schema(conn)

        assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 78
        assert [row[0] for row in conn.execute("SELECT share_address FROM library_folders")] == [None]
    finally:
        conn.close()


# --- the box in a library's settings ---


def _row(client, token, share):
    return client.post(
        "/admin/libraries/1/settings/share",
        data={"csrf_token": token, "share": share},
        headers={"HX-Request": "true"},
    ).text


def test_the_box_saves_itself_and_answers_with_its_line(one, monkeypatch):  # noqa: F811
    monkeypatch.setattr(share_address, "suggested", lambda path, mountinfo=None, host=None: None)
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        page = client.get("/admin/libraries/1/settings").text
        token = _csrf(page)
        saved = _row(client, token, r"\\tower\stl_lib")
        refused = _row(client, token, "smb://tower/stl_lib/Cat")
        page_after = client.get("/admin/libraries/1/settings").text
        cleared = _row(client, token, "")

    assert 'id="library-1-share-box"' in page and 'placeholder="smb://server/share"' in page
    assert "Network address:" in page and "works out the address" not in page
    assert saved.strip().startswith('<div id="library-1-share">')
    assert 'value="smb://tower/stl_lib"' in saved and "name-cell-error" not in saved
    # A refusal stays under the box, with what was typed in it, and saves
    # nothing; the name's line is not in the answer.
    assert "Just the server and the share" in refused and 'value="smb://tower/stl_lib/Cat"' in refused
    assert 'class="is-invalid"' in refused and "Name:" not in refused
    assert 'value="smb://tower/stl_lib"' in page_after
    assert 'id="library-1-share-box" name="share" value=""' in " ".join(cleared.split())


def test_the_box_shows_what_the_helpers_use_until_an_address_is_typed(one, monkeypatch):  # noqa: F811
    """Told without a button to press; what is typed replaces it."""
    monkeypatch.setattr(share_address, "suggested", lambda path, mountinfo=None, host=None: "smb://192.168.1.10/stl_lib")
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        page = client.get("/admin/libraries/1/settings").text
        typed = _row(client, _csrf(page), "smb://tower/stl_lib")
        cleared = _row(client, _csrf(page), "")

    for told in (page, cleared):
        told = " ".join(told.split())
        assert 'placeholder="smb://192.168.1.10/stl_lib"' in told
        assert "If empty, the tool works out the address by itself: smb://192.168.1.10/stl_lib" in told
        # Showing it saves nothing, and offers nothing to press.
        assert 'id="library-1-share-box" name="share" value=""' in told and ">Use it<" not in told
    assert 'value="smb://tower/stl_lib"' in typed


def test_without_javascript_a_refusal_comes_back_under_the_box(one, monkeypatch):  # noqa: F811
    monkeypatch.setattr(share_address, "suggested", lambda path, mountinfo=None, host=None: None)
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        token = _csrf(client.get("/admin/libraries/1/settings").text)
        answer = client.post(
            "/admin/libraries/1/settings/share", data={"csrf_token": token, "share": "tower"}, follow_redirects=True
        ).text

    assert "A share&#39;s address looks like smb://tower/Software." in answer
    assert 'value="tower"' in answer


# --- a container's mapped folder ---


def _mapped(point: str, root: str, n: int, fstype: str = "fuse.shfs", source: str = "shfs") -> str:
    """A container's mapped folder, as its /proc/self/mountinfo shows it:
    the root is the folder of the filesystem the mapping shows, the share
    first on Unraid's share filesystem."""
    return f"{n} 1 0:{n} {root} {point} rw,noatime - {fstype} {source} rw,user_id=0,group_id=0"


CONTAINER = "\n".join(
    [
        "1 0 0:1 / / rw,relatime - overlay overlay rw,lowerdir=/l,upperdir=/u,workdir=/w",
        _mapped("/libraries/stl_lib", "/stl_lib", 2),
        _mapped("/libraries/models", "/Software/3DPrinting/Models", 3),
        _mapped("/mnt/user", "/", 4),
        _mapped(r"/prints/two\040words", r"/Print\040Jobs/done", 5),
        _mapped("/config", "/omnichest-3d", 6, "btrfs", "/dev/nvme0n1p1"),
    ]
)


@pytest.mark.parametrize(
    ("path", "suggested"),
    [
        # The share is the first folder of the mapping's root...
        ("/libraries/stl_lib", "smb://tower/stl_lib"),
        ("/libraries/stl_lib/Cat/Alpha", "smb://tower/stl_lib"),
        # ...whichever folder inside a share is mapped.
        ("/libraries/models", "smb://tower/Software"),
        # /mnt/user mapped whole: the share is the first folder below it.
        ("/mnt/user/Software/3DPrinting", "smb://tower/Software"),
        ("/mnt/user", None),
        ("/prints/two words/2026", "smb://tower/Print Jobs"),
        # A folder on a disk of its own, or in the container itself.
        ("/config", None),
        ("/srv", None),
    ],
)
def test_a_folder_mapped_from_an_unraid_share_is_on_the_server_the_tool_was_reached_at(path, suggested):
    assert share_address.suggested(path, CONTAINER, host="tower") == suggested


def test_a_mapped_folder_names_no_share_without_a_server_to_put_it_on():
    assert share_address.suggested("/libraries/stl_lib", CONTAINER) is None
    assert share_address.suggested("/libraries/stl_lib", CONTAINER, host="") is None


def test_a_server_the_page_was_reached_by_that_is_no_name_gives_no_suggestion():
    assert share_address.suggested("/libraries/stl_lib", CONTAINER, host="user@tower") is None


@pytest.mark.parametrize(
    ("path", "inside"),
    [
        ("/srv/models", True),
        ("/libraries", True),
        ("/libraries/stl_lib", False),
        ("/libraries/stl_lib/Cat", False),
        ("/config", False),
    ],
)
def test_in_a_container_a_folder_no_mapping_holds_is_the_containers_own(monkeypatch, path, inside):
    monkeypatch.setattr(share_address, "in_a_container", lambda: True)
    assert share_address.inside_no_mapping(path, CONTAINER) is inside


def test_outside_a_container_the_system_disk_is_a_place_like_any_other(monkeypatch):
    monkeypatch.setattr(share_address, "in_a_container", lambda: False)
    assert share_address.inside_no_mapping("/srv/models", CONTAINER) is False


def test_a_container_is_known_by_the_file_its_engine_puts_in_it(monkeypatch, tmp_path):
    monkeypatch.setattr(share_address, "_CONTAINER_MARKS", (tmp_path / ".dockerenv", tmp_path / ".containerenv"))
    assert share_address.in_a_container() is False
    (tmp_path / ".containerenv").touch()
    assert share_address.in_a_container() is True


def test_no_mount_table_says_no_folder_is_the_containers_own(monkeypatch, tmp_path):
    monkeypatch.setattr(share_address, "in_a_container", lambda: True)
    monkeypatch.setattr(share_address, "_MOUNTINFO", tmp_path / "absent")
    assert share_address.inside_no_mapping("/srv/models") is False


def test_in_a_container_its_settings_name_the_share_on_the_server_it_was_reached_at(
    one, monkeypatch, tmp_path  # noqa: F811
):
    info = tmp_path / "mountinfo"
    info.write_text(_mapped(str(one.stl_out_path), "/stl_lib", 9) + "\n")
    monkeypatch.setattr(share_address, "_MOUNTINFO", info)
    with TestClient(create_app(one), base_url="http://tower:9791") as client:
        _login_as_admin(client)
        page = " ".join(client.get("/admin/libraries/1/settings").text.split())

    assert 'placeholder="smb://tower/stl_lib"' in page
