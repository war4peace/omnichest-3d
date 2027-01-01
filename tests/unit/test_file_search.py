"""Packs found by the names of their files:

- `file:` looks at the names and folders of every file in a pack, and `ext:`
  at the extension alone.
- A word without a key finds everything, so it looks at every file as well,
  not only at the models.
- The page looks through the names once for the list, its number and the
  counts of the filters.
"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_webui_search import _config, _login
from omnichest3d import library_db
from omnichest3d.execution import content_index
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.webui.app import create_app

PACKS = {
    "Chair": ["Seat.stl", "Sliced/seat.CTB", "Assembly guide.pdf"],
    "Lamp": ["lamp.stl", "plate.gcode.3mf", "photos/front.jpg"],
    "Stand": ["a.stl", "old.ctb/readme.txt", "notes.stand/LICENSE", "seat.ctbx"],
    "Table": ["table.step", "table.3mf"],
}


@pytest.fixture
def config(tmp_path):
    return _config(tmp_path)


@pytest.fixture
def conn(config):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    yield conn
    conn.close()


def _make(conn, tmp_path, name, files, indexed=True) -> int:
    dest = Path(tmp_path) / "stl_out" / "Animals" / name
    for relative in files:
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(relative.encode())
    record = UnitRecord(
        unit_id=f"unit-{name}",
        display_name=name,
        kind="single_archive",
        sources=["/stl_dl/x.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    if indexed:
        content_index.index_pack(conn, pack_id, dest)
    return pack_id


@pytest.fixture
def packs(conn, tmp_path):
    return {name: _make(conn, tmp_path, name, files) for name, files in PACKS.items()}


@pytest.fixture
def client(config, packs):
    with TestClient(create_app(config)) as client:
        _login(client)
        yield client


def _names(client, q) -> set[str]:
    page = client.get("/packs", params={"q": q}).text
    found = {name for name in PACKS if f">{name}<" in page}
    # The number above the list is of the same packs.
    assert f"Packs ({len(found)})" in page
    return found


@pytest.mark.parametrize(
    "q, found",
    [
        ("file:.ctb", {"Chair", "Stand"}),  # a part of a name, and folders too
        ("file:assembly", {"Chair"}),
        ("file:seat*stl", {"Chair"}),
        ("file:photos", {"Lamp"}),
        ("file:!seat", {"Lamp", "Table"}),
        ("ext:ctb", {"Chair"}),  # neither .ctbx nor the folder old.ctb
        ("ext:.CTB", {"Chair"}),
        ("ext:!ctb", {"Lamp", "Stand", "Table"}),
        ("ext:3mf", {"Lamp", "Table"}),
        ("ext:gcode.3mf", {"Lamp"}),
        ("ext:gcode.*", {"Lamp"}),
        ("ext:ct?", {"Chair"}),
        ("ext:st*", {"Chair", "Lamp", "Stand", "Table"}),
        ("ext:sta*", set()),  # the folder notes.stand holds a file without one
        ("ext:pdf file:seat", {"Chair"}),
        ("ext:zip", set()),
    ],
)
def test_the_keys_find_packs_by_their_files(client, q, found):
    assert _names(client, q) == found


@pytest.mark.parametrize(
    "word, found",
    [
        ("assembly", {"Chair"}),  # a document
        ("photos", {"Lamp"}),  # a folder of pictures
        ("seat", {"Chair", "Stand"}),  # a model of the one, a sliced file of the other
        ("table", {"Table"}),
        ("pd", {"Chair"}),  # however short
        ("!license", {"Chair", "Lamp", "Table"}),
    ],
)
def test_a_word_without_a_key_looks_at_every_file(client, word, found):
    assert _names(client, word) == found


def test_model_still_looks_at_models_only(client):
    assert _names(client, "model:seat") == {"Chair"}
    assert _names(client, "model:assembly") == set()


@pytest.mark.parametrize("term", ["%seat%", "%v2%", "%zz%"])
@pytest.mark.parametrize("key", ["any_terms", "file_terms", "ext_terms"])
def test_a_term_and_its_opposite_make_up_the_library(conn, packs, key, term):
    term = term.strip("%") if key == "ext_terms" else term
    found = library_db.packs_with_text(conn, **{key: [library_db.Term(term)]})
    others = library_db.packs_with_text(conn, **{key: [library_db.Term(term, negated=True)]})

    assert sorted([*found, *others]) == sorted(packs.values())


def test_a_pack_whose_files_were_not_read_yet_is_found_by_its_models(conn, tmp_path, packs):
    """Its list of files comes after the pack itself."""
    waiting = _make(conn, tmp_path, "Waiting", ["Bishop.stl", "bishop.pdf"], indexed=False)

    for terms in ({"any_terms": ["%bishop%"]}, {"file_terms": ["%bishop%"]}, {"ext_terms": ["stl"]}):
        assert waiting in library_db.packs_with_text(conn, **terms)


def test_a_box_without_a_word_asks_nothing(conn, packs):
    assert library_db.packs_with_text(conn, any_terms=[], file_terms=[]) is None
    # And no pack found is not the same as no word.
    assert library_db.packs_with_text(conn, any_terms=["%nothing%"]) == []
    assert library_db.search_packs(conn, found=[])[1] == 0


def test_a_hidden_pack_is_not_counted_for_a_viewer(conn, packs):
    library_db.set_pack_hidden(conn, [packs["Chair"]], hidden=True)
    found = library_db.packs_with_text(conn, file_terms=["%seat%"])

    rows, total = library_db.search_packs(conn, found=found, include_hidden=False)
    facets = library_db.pack_facet_counts(conn, found=found, include_hidden=False)

    assert [row["display_name"] for row in rows] == ["Stand"]
    assert total == 1
    assert facets.letters == {"S": 1}


def test_a_page_looks_through_the_names_once(client, monkeypatch):
    """The list, its number and the counts of the filters each asked for
    themselves before: three looks for one key pressed."""
    looks = []
    real = library_db.search._file_arm_sql
    monkeypatch.setattr(library_db.search, "_file_arm_sql", lambda *given: looks.append(given) or real(*given))

    page = client.get("/packs", params={"q": "seat"}).text

    assert "Packs (2)" in page
    assert len(looks) == 1


def test_the_help_names_the_keys(client):
    page = " ".join(client.get("/packs").text.split())

    assert "<code>file:</code> <code>model:</code>" in page
    assert "<code>ext:&lt;extension&gt;</code>" in page
