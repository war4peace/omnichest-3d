"""The envelope every clean-up look's record shares
(execution/look_records.py)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnichest3d.execution import look_records
from omnichest3d.execution.look_records import COPIES, JUNK, KINDS, MACOS_LEFTOVERS, PAIRS, Kind


@pytest.fixture
def config_path(tmp_path) -> Path:
    return tmp_path / "config"


def _library(folder_id: int = 1, path: str = "/libraries/stl_lib") -> SimpleNamespace:
    return SimpleNamespace(id=folder_id, path=Path(path))


def _save(config_path, kind=JUNK, library=None, looked_at="2026-11-08T10:00:00.000001+00:00", **body):
    library = library or _library()
    look_records.save(
        config_path, kind, folder_id=library.id, library_path=str(library.path), looked_at=looked_at, body=body
    )


def _both(looked_at, doc):
    return looked_at, doc["files"]


def test_a_record_comes_back_with_its_moment_and_its_body(config_path):
    _save(config_path, files=[[3, "a/Thumbs.db", "windows", 10, 20]])

    assert look_records.load(config_path, JUNK, _library(), _both) == (
        "2026-11-08T10:00:00.000001+00:00",
        [[3, "a/Thumbs.db", "windows", 10, 20]],
    )
    assert json.loads((config_path / "junk" / "1.json").read_text())["library_path"] == "/libraries/stl_lib"


def test_no_record_is_none(config_path):
    assert look_records.load(config_path, JUNK, _library(), _both) is None


def test_a_record_of_a_path_the_library_no_longer_has_is_none(config_path):
    _save(config_path, files=[])

    assert look_records.load(config_path, JUNK, _library(path="/libraries/moved"), _both) is None
    assert look_records.load(config_path, JUNK, _library(), _both) == ("2026-11-08T10:00:00.000001+00:00", [])


def test_a_kind_with_a_version_reads_a_record_of_another_as_none(config_path, caplog):
    _save(config_path, PAIRS, pairs=[])
    path = config_path / "duplicates" / "1-pairs.json"
    assert json.loads(path.read_text())["version"] == PAIRS.version

    doc = json.loads(path.read_text())
    doc["version"] = PAIRS.version - 1
    path.write_text(json.dumps(doc))
    with caplog.at_level(logging.INFO, logger="omnichest3d.execution.look_records"):
        assert look_records.load(config_path, PAIRS, _library(), lambda moment, d: d["pairs"]) is None
    del doc["version"]
    path.write_text(json.dumps(doc) + " ")
    assert look_records.load(config_path, PAIRS, _library(), lambda moment, d: d["pairs"]) is None
    assert "older look" in caplog.text


def test_the_copies_and_pairs_records_are_two_files_of_one_folder(config_path):
    _save(config_path, COPIES, packs=[])
    _save(config_path, PAIRS, pairs=[])

    assert sorted(p.name for p in (config_path / "duplicates").iterdir()) == ["1-pairs.json", "1.json"]


def test_a_body_cannot_use_the_envelope_s_names(config_path):
    for kind, name in [(JUNK, "library_path"), (JUNK, "looked_at"), (JUNK, "version"), (MACOS_LEFTOVERS, "read_at")]:
        with pytest.raises(ValueError, match="envelope"):
            look_records.save(config_path, kind, folder_id=1, library_path="/l", looked_at="t", body={name: "x"})
    assert not config_path.exists()


def test_a_kind_look_records_does_not_list_cannot_save(config_path):
    """A ninth look is listed in KINDS, or forget_every would never
    forget its records."""
    with pytest.raises(ValueError, match="KINDS"):
        _save(config_path, Kind("ninth"))
    assert not (config_path / "ninth").exists()


def test_the_mac_leftovers_record_written_before_the_envelope_still_loads(config_path):
    path = config_path / "macos_leftovers" / "1.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"read_at": "2026-11-04T19:30:46.704212+00:00", "library_path": "/libraries/stl_lib"}))

    assert look_records.load(config_path, MACOS_LEFTOVERS, _library(), lambda moment, d: moment) == (
        "2026-11-04T19:30:46.704212+00:00"
    )
    assert look_records.load(config_path, JUNK, _library(), lambda moment, d: moment) is None


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "[1, 2]",
        json.dumps({"library_path": "/libraries/stl_lib"}),
        json.dumps({"library_path": "/libraries/stl_lib", "looked_at": "t"}),
    ],
    ids=["not json", "not a record", "no moment", "a body decode refuses"],
)
def test_a_damaged_record_is_none_and_named_once_however_often_it_is_read(config_path, caplog, content):
    path = config_path / "junk" / "1.json"
    path.parent.mkdir(parents=True)
    path.write_text(content)

    with caplog.at_level(logging.WARNING, logger="omnichest3d.execution.look_records"):
        for _ in range(3):
            assert look_records.load(config_path, JUNK, _library(), _both) is None

    assert len(caplog.records) == 1 and str(path) in caplog.records[0].getMessage()


def test_a_record_is_read_once_until_another_look_replaces_it(config_path):
    """The Libraries page asks every record on each 3-second poll."""
    decoded = []

    def decode(moment, doc):
        decoded.append(moment)
        return moment

    _save(config_path, looked_at="first", files=[])
    for _ in range(3):
        assert look_records.load(config_path, JUNK, _library(), decode) == "first"
    _save(config_path, looked_at="second", files=[])
    for _ in range(2):
        assert look_records.load(config_path, JUNK, _library(), decode) == "second"

    assert decoded == ["first", "second"]


def test_a_record_changed_on_disk_by_hand_is_read_again(config_path):
    _save(config_path, files=[])
    assert look_records.load(config_path, JUNK, _library(), _both) == ("2026-11-08T10:00:00.000001+00:00", [])

    path = config_path / "junk" / "1.json"
    doc = json.loads(path.read_text())
    doc["files"] = [[1, "x", "windows", 1, 1]]
    path.write_text(json.dumps(doc))

    assert look_records.load(config_path, JUNK, _library(), _both)[1] == [[1, "x", "windows", 1, 1]]


def test_a_name_that_is_not_utf8_is_written_and_read_back(config_path):
    """A name holding a byte that is not UTF-8 reaches Python as a lone
    surrogate; written as UTF-8 it raised."""
    odd = os.fsdecode(b"pack/\xff._name.stl")
    _save(config_path, files=[[1, odd, "mac", 4096, 1]])

    assert look_records.load(config_path, JUNK, _library(), _both)[1] == [[1, odd, "mac", 4096, 1]]
    assert (config_path / "junk" / "1.json").read_bytes().isascii()


def test_forgetting_a_library_forgets_every_kind_and_nothing_else(config_path):
    for kind in KINDS:
        _save(config_path, kind, **({} if kind is look_records.EXTENSIONS else {"files": []}))
        _save(config_path, kind, _library(2, "/libraries/Models"), files=[])
    (config_path / "pack_tags.json").write_text("{}")
    assert look_records.load(config_path, JUNK, _library(), _both) is not None

    look_records.forget_every(config_path, 1)

    left = sorted(str(p.relative_to(config_path)) for p in config_path.rglob("*") if p.is_file())
    assert left == sorted(
        ["pack_tags.json"] + [str(kind.path(Path("."), 2)) for kind in KINDS]
    )
    assert look_records.load(config_path, JUNK, _library(), _both) is None
    look_records.forget_every(config_path, 1)  # none left: nothing to do


def test_the_stamp_is_utc_to_the_microsecond():
    moment = datetime.fromisoformat(look_records.stamp())

    assert moment.utcoffset().total_seconds() == 0
    assert len(look_records.stamp().split(".")[1].split("+")[0]) == 6


# --- the fingerprint an action is held to -------------------------------------


def test_the_fingerprint_is_the_moment_then_each_line_and_a_newline():
    """These bytes are the six listings' digests as they were, so a page
    drawn before an update and pressed after it is not refused."""
    expected = hashlib.sha1(b"2026-11-08T10:00:00.000001+00:00" + b"f3\0a/Thumbs.db\n" + b"p7\n").hexdigest()

    assert look_records.fingerprint("2026-11-08T10:00:00.000001+00:00", ["f3\0a/Thumbs.db", "p7"]) == expected


def test_no_moment_and_an_empty_one_are_the_same_fingerprint():
    """The Extensions step's list is the index's own, and a listing with
    no record had hashed an empty moment."""
    assert look_records.fingerprint(None, ["x"]) == look_records.fingerprint("", ["x"])
    assert look_records.fingerprint(None, []) == hashlib.sha1(b"").hexdigest()


def test_a_line_naming_a_file_that_is_not_utf8_is_fingerprinted():
    odd = os.fsdecode(b"pack/\xff._name.stl")

    assert look_records.fingerprint("t", [odd]) == hashlib.sha1(b"t" + b"pack/\xff._name.stl\n").hexdigest()
    assert look_records.fingerprint("t", [odd]) != look_records.fingerprint("t", ["pack/._name.stl"])
