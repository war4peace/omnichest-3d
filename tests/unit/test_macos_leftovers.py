"""What a Mac leaves behind in a library: found by every reading, listed
on an admin page, and removed when an admin presses for it, never with a
file that is something else.

One library held 21,636 such files, and seven of its packs - "Spider Man
Cadre", "Doom Shaper 2", "Et" among them - held nothing else, so they
showed as packs with no models.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import threading
import time

import pytest
from fastapi.testclient import TestClient

from tests.unit.mac_files import finder_state, fork, placeholder
from tests.unit.test_library_walks import _config, _conn
from omnichest3d import library_db, library_folders
from omnichest3d.execution import look_records, macos_leftovers
from omnichest3d.execution.macos_leftovers import LeftoversRefused, remove_leftovers
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password

STL_LIB = 1


def _tree(root, files: dict[str, bytes]):
    for relative, data in files.items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_bytes(data)
    return root


@pytest.fixture
def library(tmp_path):
    """A pack with a model and what a Mac left beside it, one holding
    nothing else, a real file named like a fork, and junk where no pack
    is."""
    config = _config(tmp_path, "stl_lib")
    root = tmp_path / "stl_lib"
    _tree(
        root / "Movies/Star Wars Pack",
        {
            "Clone.stl": b"solid Clone",
            ".DS_Store": finder_state(),
            "Unsupported/.ClonePassanger6P1.stl.icloud": placeholder("ClonePassanger6P1.stl"),
            "__MACOSX/._Clone.stl": fork(300),
            "__MACOSX/Unsupported/__Helmet.stl": fork(200),
        },
    )
    _tree(root / "Sorix3D/Spider Man Cadre", {".DS_Store": finder_state(), "__MACOSX/._Cadre.stl": fork()})
    _tree(root / "Fantasy/Odd Names", {"Base.stl": b"solid Base", "._Base.stl": b"solid not a fork"})
    _tree(root, {"Movies/.DS_Store": finder_state(), "__MACOSX/._Movies": fork()})
    return config, root


def test_a_leftover_whose_name_is_not_utf8_is_left_out_named_and_the_reading_finishes(library, caplog):
    """A name holding a byte that is not UTF-8 is a lone surrogate to
    Python, and the record, written as UTF-8, would raise
    UnicodeEncodeError and end the whole reading. The reading leaves
    such a file out and names it in the log, so neither the record nor
    any page holds its name."""
    config, root = library
    with open(os.fsencode(root / "Fantasy/Odd Names") + b"/._\xff.stl", "wb") as fh:
        fh.write(fork(300))

    with caplog.at_level(logging.WARNING, logger="omnichest3d.access"):
        reconcile_library(config, folder_id=None)

    found = _found(config)
    assert found is not None and found.packs
    assert all(leftover.path.isascii() for pack in found.packs for leftover in pack.leftovers)
    assert "Odd Names/._\\xff.stl: its name is not UTF-8" in caplog.text


def test_a_record_written_before_the_envelope_still_loads(library):
    """Written by choice_files.write, indented and UTF-8, its moment named
    `read_at`."""
    config, _root = library
    reconcile_library(config, folder_id=None)
    path = config.config_path / "macos_leftovers" / f"{STL_LIB}.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["read_at"] = doc.pop("looked_at", doc.get("read_at"))
    path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    found = _found(config)

    assert found is not None and found.looked_at == doc["read_at"]
    assert [pack.pack for pack in found.packs] == [pack["pack"] for pack in doc["packs"]]


def _folder(config):
    conn = _conn(config)
    try:
        return library_folders.folder(conn, STL_LIB)
    finally:
        conn.close()


def _found(config):
    return macos_leftovers.load(config.config_path, _folder(config))


def _pack_names(config):
    conn = _conn(config)
    try:
        return sorted(row["display_name"] for row in library_db.list_packs(conn))
    finally:
        conn.close()


# --- the reading finds them ---


def test_a_reading_lists_what_a_mac_left_in_each_pack(library):
    config, _root = library

    reconcile_library(config, folder_id=None)

    found = _found(config)
    packs = {pack.pack: pack for pack in found.packs}
    star_wars = packs["Movies/Star Wars Pack"]
    assert [(x.path, x.folder, x.files) for x in star_wars.leftovers] == [
        (".DS_Store", False, 1),
        ("Unsupported/.ClonePassanger6P1.stl.icloud", False, 1),
        ("__MACOSX", True, 2),
    ]
    assert not star_wars.nothing_else
    assert star_wars.kinds() == "1 .DS_Store, 1 iCloud placeholder, 1 __MACOSX folder (2 files)"
    assert found.placeholders == (("Movies/Star Wars Pack", "ClonePassanger6P1.stl"),)
    # Listed by its name; the removal opens it, and keeps it.
    assert [x.path for x in packs["Fantasy/Odd Names"].leftovers] == ["._Base.stl"]


def test_a_folder_holding_only_what_a_mac_left_is_not_taken_for_a_pack(library):
    config, _root = library

    result = reconcile_library(config, folder_id=None)

    assert "Spider Man Cadre" not in _pack_names(config)
    assert "Spider Man Cadre (holds only files a Mac leaves behind)" in result.skipped
    assert [pack.pack for pack in _found(config).going_packs] == ["Sorix3D/Spider Man Cadre"]


def test_a_macosx_folder_is_never_a_category_or_a_pack(tmp_path):
    config = _config(tmp_path, "stl_lib")
    root = tmp_path / "stl_lib"
    _tree(root, {"Cat/Pack/a.stl": b"solid a", "Cat/__MACOSX/Pack/._a.stl": fork(), "__MACOSX/Cat/._Pack": fork()})

    result = reconcile_library(config, folder_id=None)

    assert _pack_names(config) == ["Pack"]
    assert "__MACOSX (category level: left by a Mac)" in result.skipped
    assert "Cat/__MACOSX (left by a Mac)" in result.skipped
    assert [(x.path, x.folder) for x in _found(config).outside] == [("Cat/__MACOSX", True), ("__MACOSX", True)]


def test_a_dry_run_or_a_stopped_reading_records_nothing(library):
    config, _root = library

    reconcile_library(config, folder_id=None, dry_run=True)
    stop = threading.Event()
    stop.set()
    reconcile_library(config, folder_id=None, cancel=stop)

    assert _found(config) is None


def test_the_record_is_the_library_s_as_it_is_now(library, tmp_path):
    """A forgotten library's id taken by another, or a library pointed
    elsewhere: the record of the folder that was read is not this one's."""
    config, _root = library
    reconcile_library(config, folder_id=None)
    folder = _folder(config)

    elsewhere = library_folders.LibraryFolder(**{**folder.__dict__, "path": tmp_path / "elsewhere"})

    assert macos_leftovers.load(config.config_path, folder) is not None
    assert macos_leftovers.load(config.config_path, elsewhere) is None


# --- removed when pressed for ---


def _remove(config, **kwargs):
    return remove_leftovers(config, STL_LIB, _found(config).looked_at, who="owner", **kwargs)


def test_removing_takes_what_was_listed_and_keeps_what_is_not_what_its_name_says(library, caplog):
    config, root = library
    reconcile_library(config, folder_id=None)

    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        result = _remove(config)

    pack = root / "Movies/Star Wars Pack"
    assert sorted(p.relative_to(pack).as_posix() for p in pack.rglob("*")) == ["Clone.stl"]
    assert (root / "Fantasy/Odd Names/._Base.stl").read_bytes() == b"solid not a fork"
    assert not (root / "Movies/.DS_Store").exists() and not (root / "__MACOSX").exists()
    assert result.finished and result.kept == ["Fantasy/Odd Names/._Base.stl"]
    assert result.files == 8
    summary = result.summary()
    assert "Deleted 1 pack that held nothing else: Sorix3D/Spider Man Cadre." in summary
    assert "Kept 1 file whose content is not what its name says: Fantasy/Odd Names/._Base.stl." in summary
    messages = [r.getMessage() for r in caplog.records]
    assert "owner is deleting files a Mac leaves behind from Movies/Star Wars Pack" in messages
    assert any(m.startswith("owner deleted files a Mac leaves behind from Movies/Star Wars Pack: ") for m in messages)
    # The page now lists what is left: nothing to remove, and the kept file.
    after = _found(config)
    assert after.empty and after.kept == ("Fantasy/Odd Names/._Base.stl",)


def test_a_file_the_share_will_not_delete_is_named_on_the_page_and_in_the_log(library, monkeypatch, caplog):
    """The sweep let the refusal go unsaid - the file neither counted
    nor named anywhere, its page included - and wrote no line before it
    began."""
    from tests.unit.test_folder_moves import refuse_unlink_of

    config, root = library
    reconcile_library(config, folder_id=None)
    refuse_unlink_of(monkeypatch, "._Clone.stl")

    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        result = _remove(config)

    assert (root / "Movies/Star Wars Pack/__MACOSX/._Clone.stl").exists()
    [said] = [line for line in result.not_deleted if "._Clone.stl" in line]
    assert said.startswith("Movies/Star Wars Pack/__MACOSX/._Clone.stl: permission denied"), said
    assert "Not deleted: Movies/Star Wars Pack/__MACOSX/._Clone.stl: permission denied" in result.summary()
    lines = [(r.levelname, r.getMessage()) for r in caplog.records if "Star Wars Pack" in r.getMessage()]
    assert lines[0] == ("INFO", "owner is deleting files a Mac leaves behind from Movies/Star Wars Pack")
    # Each file named before it goes, the refused one too: the line after
    # says it stayed.
    assert ("INFO", "owner is deleting __MACOSX/._Clone.stl from Star Wars Pack") in lines[1:-1]
    assert len(lines) == 6 and all(m.endswith(" from Star Wars Pack") for _, m in lines[1:-1])
    level, message = lines[-1]
    assert level == "WARNING" and message.startswith(
        "owner deleted files a Mac leaves behind from Movies/Star Wars Pack, all but 1: "
        "__MACOSX/._Clone.stl: permission denied"
    ), message


def test_a_pack_holding_nothing_else_goes_with_its_row(library, caplog):
    """Such packs were adopted before a reading knew better: their rows
    go with their folders, as Delete Pack takes them."""
    config, root = library
    pack_id = _adopt_cadre(config, root)
    reconcile_library(config, folder_id=None)
    assert [pack.nothing_else for pack in _found(config).packs if pack.pack == "Sorix3D/Spider Man Cadre"] == [True]

    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        result = _remove(config)

    assert not (root / "Sorix3D/Spider Man Cadre").exists()
    assert "Spider Man Cadre" not in _pack_names(config)
    assert result.packs_deleted == ["Sorix3D/Spider Man Cadre"]
    named = f"the pack “Spider Man Cadre” (pack {pack_id}, {root / 'Sorix3D/Spider Man Cadre'})"
    assert any(r.getMessage().startswith(f"owner deleted {named}: 0 models") for r in caplog.records)


def test_a_pack_holding_nothing_else_is_deleted_as_delete_pack_deletes_one(library, caplog):
    """The removal deleted it with its own remove_tree and delete_pack -
    one line in the deletions log, after, and no reading of the pack when
    the folder would not go. Now Delete pack's path: a line before naming
    why, a line after, the row once the folder is proven gone."""
    config, root = library
    pack_id = _adopt_cadre(config, root)
    reconcile_library(config, folder_id=None)

    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        _remove(config)

    lines = [r.getMessage() for r in caplog.records if "Spider Man Cadre" in r.getMessage()]
    named = f"the pack “Spider Man Cadre” (pack {pack_id}, {root / 'Sorix3D/Spider Man Cadre'})"
    # The Mac's files first, a deletion of their own, each named, then
    # the pack's.
    assert lines[0] == "owner is deleting files a Mac leaves behind from Sorix3D/Spider Man Cadre"
    assert sorted(lines[1:3]) == [
        "owner is deleting .DS_Store from Spider Man Cadre",
        "owner is deleting __MACOSX/._Cadre.stl from Spider Man Cadre",
    ]
    assert lines[3].startswith("owner deleted files a Mac leaves behind from Sorix3D/Spider Man Cadre: ")
    assert lines[4].startswith(f"owner is deleting {named}: 0 models; it held only files a Mac leaves behind (")
    assert lines[-1] == f"owner deleted {named}: 0 models"
    assert "Spider Man Cadre" not in _pack_names(config)


def _adopt_cadre(config, root) -> int:
    """The row of a pack that holds nothing else, as an old version
    made one (test_a_pack_holding_nothing_else_goes_with_its_row)."""
    conn = _conn(config)
    try:
        return library_db.adopt_pack(
            conn,
            unit_id="adopted-cadre",
            display_name="Spider Man Cadre",
            stl_out_path=str(root / "Sorix3D/Spider Man Cadre"),
            run_id="reconcile-before-135",
            accepted_at="2026-10-06T00:00:00+00:00",
            print_technology=None,
            dest_manifest_hash=None,
            model_rows=(),
        )
    finally:
        conn.close()


def _refuse_rmdir_of(monkeypatch, folder) -> None:
    """The share refusing to remove one folder, known by its whole path:
    shutil.rmtree removes a folder by name beside a dir_fd."""
    real = os.rmdir

    def rmdir(path, *, dir_fd=None):
        name = os.fsdecode(path)
        whole = os.path.join(os.readlink(f"/proc/self/fd/{dir_fd}"), name) if dir_fd is not None else name
        if whole == str(folder):
            raise PermissionError(errno.EACCES, "Permission denied", whole)
        return real(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "rmdir", rmdir)


def test_a_pack_whose_folder_will_not_go_is_named_and_its_row_stays(library, monkeypatch, caplog):
    """What a Mac left is removed, the folder the share will not remove
    is named with why, and its row stays for the next press - files
    first, row second, as Delete Pack."""
    config, root = library
    pack_id = _adopt_cadre(config, root)
    reconcile_library(config, folder_id=None)
    cadre = root / "Sorix3D/Spider Man Cadre"
    _refuse_rmdir_of(monkeypatch, cadre)

    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        result = _remove(config)

    [said] = result.not_deleted
    assert said.startswith("Sorix3D/Spider Man Cadre: ") and "permission denied" in said, said
    assert result.packs_deleted == []
    assert "Not deleted: Sorix3D/Spider Man Cadre: " in result.summary()
    assert cadre.is_dir() and list(cadre.rglob("*")) == []
    assert "Spider Man Cadre" in _pack_names(config)
    named = f"the pack “Spider Man Cadre” (pack {pack_id}, {cadre})"
    assert any(r.getMessage().startswith(f"owner could not delete {named}: ") for r in caplog.records)
    # The rest of the library's leftovers went.
    assert not (root / "Movies/Star Wars Pack/.DS_Store").exists() and not (root / "__MACOSX").exists()


def test_a_pack_given_a_real_file_since_the_reading_stays(library):
    config, root = library
    reconcile_library(config, folder_id=None)
    (root / "Sorix3D/Spider Man Cadre/Cadre.stl").write_bytes(b"solid Cadre")

    result = _remove(config)

    assert sorted(p.name for p in (root / "Sorix3D/Spider Man Cadre").iterdir()) == ["Cadre.stl"]
    assert result.packs_deleted == []


def test_a_pack_the_page_did_not_name_as_going_never_goes(library):
    """Its model deleted by hand after the reading: the page said only its
    junk would go, so only its junk goes."""
    config, root = library
    reconcile_library(config, folder_id=None)
    (root / "Movies/Star Wars Pack/Clone.stl").unlink()

    _remove(config)

    assert (root / "Movies/Star Wars Pack").is_dir()


def test_a_newer_reading_refuses_the_page_drawn_before_it(library):
    config, root = library
    reconcile_library(config, folder_id=None)
    old = _found(config).looked_at

    with pytest.raises(LeftoversRefused, match="read again since the page was drawn"):
        remove_leftovers(config, STL_LIB, old + "-before", who="owner")

    assert (root / "Movies/.DS_Store").exists()


def test_a_read_only_library_is_refused_before_anything_goes(library, monkeypatch):
    config, root = library
    reconcile_library(config, folder_id=None)
    monkeypatch.setattr(
        library_folders, "state", lambda conn, library: library_folders.FolderState(read_only=True, unavailable=False)
    )

    with pytest.raises(LeftoversRefused):
        _remove(config)

    assert (root / "Movies/.DS_Store").exists()


def test_a_removed_placeholder_s_index_row_goes_and_the_pack_s_size_with_it(library):
    """Indexed by an old version, whose name rule was narrower: the row
    goes, and the size the index sums for the pack."""
    config, root = library
    reconcile_library(config, folder_id=None)
    conn = _conn(config)
    pack_id = library_db.find_pack_by_stl_out_path(conn, str(root / "Movies/Star Wars Pack"))["id"]
    library_db.write_pack_files(
        conn,
        pack_id,
        [
            library_db.IndexedFile("Clone.stl", 11, 1, 1, b"\0" * 32),
            library_db.IndexedFile("Unsupported/.ClonePassanger6P1.stl.icloud", 160, 1, 2, b"\1" * 32),
        ],
    )
    library_db.mark_pack_indexed(conn, pack_id)
    conn.close()

    _remove(config)

    conn = _conn(config)
    assert library_db.pack_file_paths(conn, pack_id) == ["Clone.stl"]
    assert conn.execute("SELECT size_bytes FROM packs WHERE id = ?", (pack_id,)).fetchone()[0] == 11
    conn.close()


def test_a_stopped_removal_leaves_the_rest_listed_and_pressing_again_finishes_it(library):
    config, root = library
    reconcile_library(config, folder_id=None)
    stop = threading.Event()

    first = _remove(config, cancel=stop, on_progress=lambda result: stop.set())

    assert not first.finished and first.visited == 1
    assert "Stopped after 1 of 5; Remove them again finishes it." in first.summary()
    assert len(_found(config).packs) + len(_found(config).outside) == 4

    second = _remove(config)

    assert second.finished and not (root / "__MACOSX").exists()


def test_a_second_copy_on_another_disk_does_not_keep_a_pack_that_held_nothing_else(library, monkeypatch):
    from tests.unit.test_share_copies import SecondDisk

    config, root = library
    reconcile_library(config, folder_id=None)
    disk = SecondDisk(monkeypatch)
    disk.hold(root / "Sorix3D/Spider Man Cadre/.DS_Store")

    result = _remove(config)

    assert not (root / "Sorix3D/Spider Man Cadre").exists() and result.packs_deleted


def test_forgetting_a_library_forgets_its_record(tmp_path):
    from omnichest3d.execution.forget_library import forget_library

    config = _config(tmp_path, "stl_lib", "Models")
    _tree(tmp_path / "Models/Cat/Pack", {"a.stl": b"solid a", ".DS_Store": finder_state()})
    reconcile_library(config, folder_id=None)
    record = look_records.MACOS_LEFTOVERS.path(config.config_path, 2)
    assert record.exists()

    forget_library(config, 2)

    assert not record.exists()


# --- the page ---


@pytest.fixture
def client(library):
    config, _root = library
    conn = _conn(config)
    admin = library_db.add_user(conn, "owner", "admin")
    library_db.set_user_password_hash(conn, admin, hash_password("testpass123"))
    conn.close()
    with TestClient(create_app(config)) as c:
        page = c.get("/login").text
        c.post("/login", data={"display_name": "owner", "password": "testpass123", "csrf_token": _csrf(page)})
        yield c


def _csrf(html):
    return html.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]


def _wait(runner, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if runner.current is not None and runner.current.status != "running":
            return runner.current
        time.sleep(0.02)
    raise AssertionError("job did not finish in time")


def test_the_page_before_any_look_offers_one(client):
    """The page waited for the library's next import, and said so; it
    has its own look now."""
    text = " ".join(client.get(f"/admin/libraries/{STL_LIB}/macos").text.split())

    assert "Not yet checked." in text
    assert ">Check</button>" in text and f'action="/admin/libraries/{STL_LIB}/macos/look"' in text
    assert "Remove them" not in text and "next import" not in text
    # Its look starts by itself once the page has loaded.
    assert f'hx-post="/admin/libraries/{STL_LIB}/macos/look" hx-trigger="load"' in text


def test_the_page_names_what_goes_and_its_button_removes_it(client, library):
    config, root = library
    reconcile_library(config, folder_id=None)

    page = client.get(f"/admin/libraries/{STL_LIB}/macos")

    text = " ".join(page.text.split())
    assert page.status_code == 200
    assert "<p>7 files in 3 packs, and 2 entries where no pack is: " in text
    assert "Packs that go with them" in text and "Sorix3D/Spider Man Cadre" in text
    assert "<code>ClonePassanger6P1.stl</code>" in text
    assert "1 .DS_Store, 1 __MACOSX folder (1 file)" in text
    # Held to the record's stamp, under the name every step's action
    # field has.
    assert f'name="fingerprint" value="{_found(config).looked_at}"' in text

    done = client.post(
        f"/admin/libraries/{STL_LIB}/macos/remove",
        data={"csrf_token": _csrf(page.text), "fingerprint": _found(config).looked_at},
        follow_redirects=False,
    )

    # Back to the step.
    assert done.status_code == 303 and done.headers["location"] == f"/admin/libraries/{STL_LIB}/cleanup?step=macos"
    job = _wait(client.app.state.import_jobs)
    assert job.status == "succeeded", job.error
    assert not (root / "Sorix3D/Spider Man Cadre").exists()
    import_page = " ".join(client.get(f"/admin/libraries?library={STL_LIB}").text.split())
    # The tab draws no job panel: its row says where the check stands, and the
    # step what the job did.
    assert "</strong>: done" not in import_page
    after = " ".join(client.get(f"/admin/libraries/{STL_LIB}/macos").text.split())
    assert "Deleted 1 pack that held nothing else" in after
    assert "No Mac leftovers in this library." in after
    # What it kept is one line; the log names each.
    assert "1 file named like a Mac's is something else, and stays. The log names each." in after
    assert "<code>Fantasy/Odd Names/._Base.stl</code>" not in after
    assert ">Refresh</button>" in after


def test_each_list_is_drawn_open_under_the_button(client, library):
    """Each list headed by its count, drawn open under Remove them."""
    config, _root = library
    reconcile_library(config, folder_id=None)

    page = client.get(f"/admin/libraries/{STL_LIB}/macos").text

    assert "<details" not in page.split("<main", 1)[1]
    text = " ".join(page.split())
    assert "<h3>Packs that go with them (1)</h3>" in text and "<h3>Where no pack is (2)</h3>" in text
    assert "<h3>What goes from each pack (3)</h3>" in text
    assert text.index(">Remove them</button>") < text.index('id="macos-going"')


# --- looked for from the page ---


def _without_stamp(found):
    return (found.packs, found.outside, found.library_path)


def test_a_look_writes_the_record_a_reading_writes(library):
    """The content index never records a Mac's own files, so the Junk look
    cannot see them, and the list waited for an import: one library had
    none shipped. The look walks as a reading does, and keeps the same
    record."""
    config, _root = library
    conn = _conn(config)
    library_folders.sync(conn, config)  # the library's row, as the app always has it
    conn.close()

    looked = macos_leftovers.look_for_leftovers(config, STL_LIB)

    assert looked.finished and (looked.total, looked.visited) == (3, 3)
    by_look = _found(config)
    assert looked.found == by_look
    reconcile_library(config, folder_id=None)
    assert _without_stamp(by_look) == _without_stamp(_found(config))
    assert looked.summary().startswith("Found 7 files a Mac left behind (")
    assert looked.summary().endswith(
        "in 3 packs, and 2 where no pack is. 1 of the packs holds nothing else, and goes with them: the page names it."
    )


def test_a_stopped_look_keeps_nothing_and_the_record_before_it_stays(library):
    config, _root = library
    reconcile_library(config, folder_id=None)
    before = _found(config)
    stop = threading.Event()
    stop.set()

    looked = macos_leftovers.look_for_leftovers(config, STL_LIB, cancel=stop)

    assert not looked.finished and looked.found is None
    assert looked.summary() == "Stopped after 0 of 3 packs; nothing was kept. Press Refresh to finish."
    assert _found(config) == before


def test_a_look_refuses_a_share_that_is_not_there(library):
    """Walked, a share that is not mounted holds nothing: the look would
    have recorded the library as holding nothing a Mac left."""
    config, root = library
    reconcile_library(config, folder_id=None)
    before = _found(config)
    root.rename(root.with_name("stl_lib elsewhere"))

    with pytest.raises(LeftoversRefused, match="is not a folder"):
        macos_leftovers.look_for_leftovers(config, STL_LIB)

    root.with_name("stl_lib elsewhere").rename(root)
    assert _found(config) == before


def test_the_page_s_look_lists_them_and_a_page_drawn_before_it_is_refused(client, library):
    config, root = library
    reconcile_library(config, folder_id=None)
    old_page = client.get(f"/admin/libraries/{STL_LIB}/macos").text
    (root / "Fantasy/Odd Names/.DS_Store").write_bytes(finder_state())

    looked = client.post(
        f"/admin/libraries/{STL_LIB}/macos/look", data={"csrf_token": _csrf(old_page)}, follow_redirects=False
    )

    assert looked.status_code == 303 and looked.headers["location"] == f"/admin/libraries/{STL_LIB}/cleanup?step=macos"
    job = _wait(client.app.state.import_jobs)
    assert job.status == "succeeded", job.error
    import_page = " ".join(client.get(f"/admin/libraries?library={STL_LIB}").text.split())
    # The tab draws no job panel: its row says where the check stands, and the
    # step what the job did.
    assert "</strong>: done" not in import_page
    page = " ".join(client.get(f"/admin/libraries/{STL_LIB}/macos").text.split())
    assert "Found 8 files a Mac left behind (" in page
    assert "<p>8 files in 3 packs" in page and "Checked: <time" in page and ">Refresh</button>" in page
    # The page drawn before the look removes nothing: the look replaced
    # its list.
    with pytest.raises(LeftoversRefused, match="read again since the page was drawn"):
        remove_leftovers(config, STL_LIB, old_page.split('name="fingerprint" value="')[1].split('"')[0], who="owner")
    assert (root / "Fantasy/Odd Names/.DS_Store").exists()


def test_the_import_page_links_the_check_before_any_look(client, library):
    """The link showed only once a record listed something, so a library
    not read had no way to the page."""
    from tests.unit.test_import_review import _import

    config, _root = library
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    macos_leftovers.forget(config.config_path, STL_LIB)

    text = " ".join(client.get(f"/admin/libraries?library={STL_LIB}").text.split())

    assert f'id="check-about-{STL_LIB}-macos"' in text
    row = text.split(f'id="check-about-{STL_LIB}-macos"', 1)[1].split("</td>", 1)[1].split("</tr>", 1)[0]
    # A look starts from its row, and comes back to the tab.
    assert "Not yet checked" in row and f'action="/admin/libraries/{STL_LIB}/macos/look"' in row
    assert f'name="back" value="/admin/libraries?library={STL_LIB}"' in row and ">Check</button>" in row


def test_the_finished_import_links_the_page_with_its_count(client, library):
    from tests.unit.test_import_review import _import

    config, _root = library
    reconcile_library(config, folder_id=None)  # so the import is not a first reading, held for review
    _import(config, STL_LIB)

    text = " ".join(client.get(f"/admin/libraries?library={STL_LIB}").text.split())

    row = text.split(f'id="check-about-{STL_LIB}-macos"', 1)[1].split("</td>", 1)[1].split("</tr>", 1)[0]
    assert "7 files in 3 packs, and 2 entries where no pack is: " in row
    # Something to do opens the step: what goes is shown before it goes.
    assert f'<a class="button" href="/admin/libraries/{STL_LIB}/cleanup?step=macos">Review them</a>' in row


def test_the_finished_import_lists_the_checks_in_the_order_they_are_run(client, library):
    """Top down, each removal changing what the checks below it find
    (architecture.md, "A step looks, and then acts"): a model without
    its extension is no model to them; junk beside a folder's one
    subfolder keeps compaction off it; compaction moves files a duplicates
    list names. A Mac's leftovers are junk of another kind, beside it."""
    from tests.unit.test_import_review import _import

    config, _root = library
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)

    text = " ".join(client.get(f"/admin/libraries?library={STL_LIB}").text.split())

    order = ["extensions", "junk", "macos", "compaction", "duplicates", "pairs", "windows_names"]
    places = [text.index(f'id="check-about-{STL_LIB}-{key}"') for key in order]
    assert places == sorted(places)
    assert text.index("<h3>Clean-up</h3>") < places[0] < places[-1] < text.index(">Clean up this library</a>")
