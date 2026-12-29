"""The Filaments page: the full read of Spoolman
(omnichest3d/spoolman.py), what the records mean on the List view and
the cards (webui/filament_list.py), the search box and its controls
(webui/filament_search.py), each account's view (schema 81), Export
(webui/filament_export.py), and the page with its line about Spoolman
(webui/routes_filaments.py).

The page's tests run against a real HTTP server (the `fake_spoolman`
fixture), as the heartbeat's do: what the page shows is what crossed
the socket, or the copy when nothing did.
"""

from __future__ import annotations

import csv
import dataclasses
import html
import io
import json
import re
import sqlite3
import time
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_activity import _viewer
from tests.unit.test_webui_search import _login
from omnichest3d import library_db, settings, spoolman
from omnichest3d.config import Config
from omnichest3d.webui import filament_export, filament_list, filament_search
from omnichest3d.webui.app import create_app
from omnichest3d.webui.filament_list import EMPTY, FULL, NOT_KNOWN
from omnichest3d.webui.filament_search import parse


@pytest.fixture(autouse=True)
def no_variable(monkeypatch):
    monkeypatch.delenv(settings.SPOOLMAN_URL.env, raising=False)


# --- Spoolman's records, as 0.27.1 sends them ---------------------------------


def _filament(fid, name, *, brand="Bambu Lab", material="PLA", weight=1000.0, colour="000000", extra=None, **more):
    record = {
        "id": fid,
        "registered": "2026-12-02T22:16:40Z",
        "name": name,
        "vendor": {"id": 1, "name": brand, "extra": {}},
        "material": material,
        "density": 1.24,
        "diameter": 1.75,
        "extra": {key: json.dumps(value) for key, value in (extra or {}).items()},
        **more,
    }
    if weight is not None:
        record["weight"] = weight
    if colour is not None:
        record["color_hex"] = colour
    return record


def _spool(sid, filament, *, state="Unopened", fmt=None, used=0.0, remaining=None, archived=False, extra=None, **more):
    values = {"omnichest_state": state} if state else {}
    if fmt:
        values["omnichest_format"] = fmt
    values |= extra or {}
    record = {
        "id": sid,
        "registered": "2026-12-02T22:16:41Z",
        "filament": filament,
        "used_weight": used,
        "archived": archived,
        "extra": {key: json.dumps(value) for key, value in values.items()},
        **more,
    }
    if remaining is not None:
        record["remaining_weight"] = remaining
    elif filament.get("weight") is not None:
        # Spoolman's own sum: a spool with no weight is full.
        record["remaining_weight"] = filament["weight"] - used
    return record


def _fields(entity, *extra):
    tools = [
        {"key": f.key, "name": f.name, "field_type": f.field_type, "order": n, "entity_type": entity}
        for n, f in enumerate(f for f in spoolman.SETUP_FIELDS if f.entity == entity)
    ]
    return tuple(tools) + tuple({"entity_type": entity, "order": 50 + n, **e} for n, e in enumerate(extra))


def _inventory(filaments, spools, *, filament_fields=None, spool_fields=None, currency="EUR", keeps_fields=True):
    return spoolman.Inventory(
        version="0.27.1",
        filaments=tuple(filaments),
        spools=tuple(spools),
        filament_fields=_fields("filament") if filament_fields is None else tuple(filament_fields),
        spool_fields=_fields("spool") if spool_fields is None else tuple(spool_fields),
        currency=currency,
        keeps_fields=keeps_fields,
    )


def _lines(row):
    return [(line.count, line.state, line.left, line.values["format"].text) for line in row.lines]


def _headings(listing):
    return [column.heading for column in listing.columns]


# --- the List view --------------------------------------------------------------


def test_one_row_a_filament_its_alike_spools_on_one_line_by_format():
    """"2x" joins only spools whose line is the same, their format among
    it."""
    violet = _filament(72, "Matte Violet")
    black = _filament(62, "Black", material="ABS")
    listing = filament_list.build(
        _inventory(
            [violet, black],
            [
                _spool(64, black, state="Ordered"),
                _spool(65, black, state="Ordered"),
                _spool(23, violet, fmt="Spool"),
                _spool(24, violet, fmt="Refill"),
                _spool(25, violet),
            ],
        )
    )

    by_id = {row.filament_id: row for row in listing.rows}
    assert _lines(by_id[62]) == [(2, "Ordered", "1,000 g", "Spool")]
    assert by_id[62].lines[0].spool_ids == [64, 65]
    # No Format is a Spool, so spool 25 joins spool 23.
    assert _lines(by_id[72]) == [(2, "Unopened", "1,000 g", "Spool"), (1, "Unopened", "1,000 g", "Refill")]
    assert by_id[72].lines[0].spool_ids == [23, 25]


def test_the_lines_run_opened_unopened_ordered():
    f = _filament(1, "Basic Black")
    row = filament_list.build(
        _inventory(
            [f],
            [_spool(3, f, state="Ordered"), _spool(1, f, state="Unopened"), _spool(2, f, state="Opened", used=340.0)],
        )
    ).rows[0]

    assert [line.state for line in row.lines] == ["Opened", "Unopened", "Ordered"]


def test_weights_full_and_not_known():
    """An Ordered or Unopened spool with no weight counts as full; any
    other with none is not known. An Opened one with nothing used is not
    known."""
    known = _filament(1, "Known")
    unweighed = _filament(2, "Unweighed", weight=None)
    listing = filament_list.build(
        _inventory(
            [known, unweighed],
            [
                _spool(1, known, state="Opened", used=340.0),
                _spool(2, known, state="Opened"),
                _spool(3, unweighed, state="Unopened"),
                _spool(4, unweighed, state="Ordered"),
                _spool(5, unweighed, state="Opened", used=100.0),
                _spool(6, unweighed, state="", used=5.0),
            ],
        )
    )

    lefts = {spool_id: line.left for row in listing.rows for line in row.lines for spool_id in line.spool_ids}
    assert lefts == {1: "660 g", 2: NOT_KNOWN, 3: FULL, 4: FULL, 5: NOT_KNOWN, 6: NOT_KNOWN}


def test_an_initial_weight_on_the_spool_gives_the_weight_left():
    """Spoolman works a weight out from the spool's own initial weight
    when its filament has none."""
    f = _filament(1, "Hyper PLA Grass Green", weight=None)
    row = filament_list.build(_inventory([f], [_spool(1, f, state="Opened", used=450.0, remaining=550.0)])).rows[0]

    assert row.lines[0].left == "550 g"


def test_the_box_as_it_opens_hides_empty_spools_and_a_filament_left_with_none():
    """Archived in Spoolman is Empty; `state:!empty` leaves those spools
    out, and a filament with no other goes with them. Asked for, they
    show, last and with no weight."""
    some = _filament(1, "Some left")
    none_left = _filament(2, "All used")
    inventory = _inventory(
        [some, none_left],
        [_spool(1, some), _spool(2, some, archived=True), _spool(3, none_left, archived=True, state="Opened")],
    )

    listing = filament_list.build(inventory, query=parse(filament_search.DEFAULT))
    assert [row.filament_id for row in listing.rows] == [1]
    assert _lines(listing.rows[0]) == [(1, "Unopened", "1,000 g", "Spool")]
    assert listing.spools == 3

    everything = filament_list.build(inventory, query=parse(""))
    assert {row.filament_id: _lines(row) for row in everything.rows} == {
        1: [(1, "Unopened", "1,000 g", "Spool"), (1, EMPTY, "", "Spool")],
        2: [(1, EMPTY, "", "Spool")],
    }
    emptied = filament_list.build(inventory, query=parse("state:empty"))
    assert {row.filament_id: _lines(row) for row in emptied.rows} == {
        1: [(1, EMPTY, "", "Spool")],
        2: [(1, EMPTY, "", "Spool")],
    }
    assert filament_list.state_of(_spool(9, some, state="Opened", archived=True)) == EMPTY


def test_a_filament_with_no_spool_is_never_shown_but_counted():
    kept = _filament(1, "Kept")
    listing = filament_list.build(_inventory([kept, _filament(2, "Left behind")], [_spool(1, kept)]))

    assert [row.filament_id for row in listing.rows] == [1]
    assert (listing.filaments, listing.spools, listing.no_spool) == (2, 1, 1)


def test_a_filament_added_since_the_list_was_read_comes_with_its_spool():
    newer = _filament(9, "Newer")
    listing = filament_list.build(_inventory([], [_spool(1, newer)]))

    assert [row.filament_id for row in listing.rows] == [9] and listing.filaments == 1


def test_dry_first_on_the_filament_or_on_the_spool_marks_the_line():
    damp = _filament(1, "Damp", extra={"omnichest_dry_first": True})
    dry = _filament(2, "Dry")
    listing = filament_list.build(
        _inventory(
            [damp, dry],
            [_spool(1, damp), _spool(2, dry, extra={"omnichest_dry_first": True}), _spool(3, dry, state="Opened")],
        )
    )

    marks = {spool_id: line.dry for row in listing.rows for line in row.lines for spool_id in line.spool_ids}
    assert marks == {1: True, 2: True, 3: False}


def test_the_one_value_rule_leaves_out_a_column_empty_or_the_same_throughout():
    """Diameter at 1.75 everywhere, Where empty everywhere."""
    a = _filament(1, "A", brand="Bambu Lab", material="PLA")
    b = _filament(2, "B", brand="Eryone", material="PLA", weight=500.0)
    listing = filament_list.build(_inventory([a, b], [_spool(1, a), _spool(2, b)]))

    # Material, Colour, Format, Diameter, Where and Price, and the swatch,
    # are each one value or none for everything.
    assert _headings(listing) == ["Brand", "Name", "Net weight", "Spools"]
    assert not listing.swatch


def test_the_rule_counts_what_is_not_shown():
    """Empty spools and filaments with no spool count, so what is shown
    never makes a column come or go."""
    shown = _filament(1, "Shown", material="PLA")
    spoolless = _filament(2, "No spool", material="PETG")
    listing = filament_list.build(
        _inventory(
            [shown, spoolless],
            [_spool(1, shown, fmt="Spool"), _spool(2, shown, fmt="Refill", archived=True, location="Shelf 2")],
        )
    )

    assert [row.filament_id for row in listing.rows] == [1]
    assert {"Material", "Format", "Where"} <= set(_headings(listing))


def test_a_blank_beside_one_value_keeps_the_column():
    a = _filament(1, "A")
    listing = filament_list.build(_inventory([a], [_spool(1, a, location="Shelf 1"), _spool(2, a, state="Opened")]))

    assert "Where" in _headings(listing)


def test_the_columns_run_in_the_plans_order_with_the_households_own_after():
    """Every field the setup did not add is the household's, a
    filament's before a spool's, in Spoolman's order."""
    a = _filament(
        1,
        "A",
        brand="Bambu Lab",
        material="PLA",
        weight=1000.0,
        colour="FF0000",
        extra={"omnichest_color_family": "Red", "nozzle": "0.4", "omnichest_product": "PLA Basic"},
        diameter=1.75,
    )
    b = _filament(
        2,
        "B",
        brand="Eryone",
        material="PETG",
        weight=500.0,
        colour="00FF00",
        extra={"omnichest_color_family": "Green", "nozzle": "0.6"},
        price=21.5,
    )
    b["diameter"] = 2.85
    listing = filament_list.build(
        _inventory(
            [a, b],
            [
                _spool(1, a, fmt="Refill", location="Shelf 1", price=19.99, extra={"lot": 3}),
                _spool(2, b, fmt="Spool", location="Shelf 2", extra={"lot": 4}),
            ],
            filament_fields=_fields(
                "filament",
                {"key": "omnichest_product", "name": "Product", "field_type": "text"},
                {"key": "nozzle", "name": "Nozzle", "field_type": "text"},
            ),
            spool_fields=_fields("spool", {"key": "lot", "name": "Lot", "field_type": "integer"}),
        )
    )

    assert _headings(listing) == [
        "Brand",
        "Name",
        "Material",
        "Color",
        "Format",
        "Diameter",
        "Net weight",
        "Spools",
        "Where",
        "Price (EUR)",
        "Product",
        "Nozzle",
        "Lot",
    ]
    assert listing.swatch
    by_id = {row.filament_id: row for row in listing.rows}
    # A spool's price, else its filament's.
    assert [line.values["price"].text for line in by_id[1].lines] == ["19.99"]
    assert [line.values["price"].text for line in by_id[2].lines] == ["21.50"]
    assert by_id[2].values["diameter"].text == "2.85 mm"
    assert [line.values["spool.lot"].text for line in by_id[1].lines] == ["3"]


def test_a_households_own_fields_are_shown_by_their_kind():
    fields = _fields(
        "filament",
        {"key": "tested", "name": "Tested", "field_type": "boolean"},
        {"key": "since", "name": "Since", "field_type": "datetime"},
        {"key": "temp", "name": "Temp", "field_type": "float"},
        {"key": "tags", "name": "Tags", "field_type": "choice", "multi_choice": True},
    )
    a = _filament(
        1, "A", extra={"tested": True, "since": "2026-11-30T09:00:00Z", "temp": 215.5, "tags": ["matte", "fast"]}
    )
    b = _filament(2, "B", extra={"tested": False})
    listing = filament_list.build(_inventory([a, b], [_spool(1, a), _spool(2, b)], filament_fields=fields))

    values = {row.filament_id: row.values for row in listing.rows}
    assert values[1]["filament.tested"].text == "Yes" and values[2]["filament.tested"].text == "No"
    assert values[1]["filament.since"].date == "2026-11-30T09:00:00Z"
    assert values[1]["filament.temp"].text == "215.5"
    assert values[1]["filament.tags"].text == "matte, fast"


def test_the_starting_order_is_material_brand_name():
    rows = [
        _filament(1, "Zebra", brand="Bambu Lab", material="PLA"),
        _filament(2, "Apple", brand="Eryone", material="PLA"),
        _filament(3, "Mango", brand="Bambu Lab", material="PLA"),
        _filament(4, "Olive", brand="Rosa3D", material="ABS"),
    ]
    listing = filament_list.build(_inventory(rows, [_spool(n, f) for n, f in enumerate(rows, 1)]))

    assert [row.values["name"].text for row in listing.rows] == ["Olive", "Mango", "Zebra", "Apple"]
    assert listing.sort == "material" and not listing.descending


def test_a_heading_sorts_and_again_reverses_a_blank_last_either_way():
    rows = [
        _filament(1, "Light", weight=250.0),
        _filament(2, "Heavy", weight=1000.0),
        _filament(3, "Unknown", weight=None),
        _filament(4, "Middle", weight=500.0),
    ]
    inventory = _inventory(rows, [_spool(n, f) for n, f in enumerate(rows, 1)])

    def names(sort):
        return [row.values["name"].text for row in filament_list.build(inventory, sort=sort).rows]

    assert names("weight") == ["Light", "Middle", "Heavy", "Unknown"]
    assert names("-weight") == ["Heavy", "Middle", "Light", "Unknown"]
    # A column the page does not show, or no column at all, is the start.
    assert filament_list.build(inventory, sort="diameter").sort == "material"
    assert filament_list.build(inventory, sort="--weight").sort == "material"
    assert filament_list.build(inventory, sort="spools").sort == "material"


def test_a_spool_column_sorts_a_row_by_its_lowest_going_up_and_highest_going_down():
    a, b = _filament(1, "A"), _filament(2, "B")
    inventory = _inventory(
        [a, b],
        [
            _spool(1, a, price=10.0),
            _spool(2, a, state="Opened", price=40.0),
            _spool(3, b, price=20.0),
        ],
    )

    assert [r.filament_id for r in filament_list.build(inventory, sort="price").rows] == [1, 2]
    assert [r.filament_id for r in filament_list.build(inventory, sort="-price").rows] == [1, 2]
    assert [r.filament_id for r in filament_list.build(inventory, sort="-name").rows] == [2, 1]


def test_a_households_number_field_holding_a_word_still_sorts():
    fields = _fields("filament", {"key": "temp", "name": "Temp", "field_type": "integer"})
    rows = [
        _filament(1, "A", extra={"temp": 215}),
        _filament(2, "B", extra={"temp": "hot"}),
        _filament(3, "C", extra={"temp": 190}),
    ]
    inventory = _inventory(rows, [_spool(n, f) for n, f in enumerate(rows, 1)], filament_fields=fields)

    assert [r.filament_id for r in filament_list.build(inventory, sort="filament.temp").rows] == [3, 1, 2]
    assert [r.filament_id for r in filament_list.build(inventory, sort="-filament.temp").rows] == [2, 1, 3]


@pytest.mark.parametrize("odd", [10**400, -(10**400), float("inf"), float("nan")], ids=["huge", "-huge", "inf", "nan"])
def test_a_number_past_a_floats_range_is_no_number(odd):
    """JSON allows an integer of any length, and float() refused one of
    400 digits, so the page answered 500. Such a number, an infinity or a
    NaN, in each place the list reads a number, is shown as none."""
    fields = _fields(
        "filament",
        {"key": "count", "name": "Count", "field_type": "integer"},
        {"key": "temp", "name": "Temp", "field_type": "float"},
    )
    odd_one = _filament(1, "Odd", weight=odd, diameter=odd, price=odd, extra={"count": odd, "temp": odd})
    plain = _filament(2, "Plain", extra={"count": 3, "temp": 215.5})
    spools = [_spool(1, odd_one, state="Opened", used=odd, remaining=odd, price=odd), _spool(2, plain, price=21.5)]
    inventory = _inventory([odd_one, plain], spools, filament_fields=fields)

    for sort in ("", "weight", "-price", "diameter", "filament.count", "-filament.temp"):
        listing = filament_list.build(inventory, sort=sort)
        values = {row.filament_id: row.values for row in listing.rows}
        assert [values[1][key].text for key in ("weight", "diameter")] == ["", ""]
        assert values[2]["weight"].text == "1,000 g" and values[2]["filament.temp"].text == "215.5"
    odd_line = next(row for row in listing.rows if row.filament_id == 1).lines[0]
    assert odd_line.values["price"].text == "" and odd_line.left == filament_list.NOT_KNOWN
    headings, written = _exported(inventory, raw="")
    assert [row[1] for row in written] == ["Odd", "Plain"]
    assert [row[headings.index("Net weight (g)")] for row in written] == ["", "1000"]


def test_colours_and_their_opacity_and_nothing_else_reach_a_style():
    """Only hex digits reach a style attribute."""
    assert filament_list.colours({"color_hex": "D89DB680"}) == (filament_list.Colour("D89DB6", 0.5),)
    assert filament_list.colours({"multi_color_hexes": "E53935,FDD835,1E88E5", "color_hex": "000000"}) == (
        filament_list.Colour("E53935", 1.0),
        filament_list.Colour("FDD835", 1.0),
        filament_list.Colour("1E88E5", 1.0),
    )
    assert filament_list.colours({"color_hex": "red;background:url(x)"}) == ()
    assert filament_list.colours({}) == ()


def test_a_row_unfolds_to_what_is_rarely_needed():
    """The maker's page, the shop, the date bought, the comment, First
    used and Emptied."""
    f = _filament(1, "Lipstick Red", comment="Prints best at 240", extra={"omnichest_url": "https://example.com/red"})
    row = filament_list.build(
        _inventory(
            [f],
            [
                _spool(
                    1,
                    f,
                    state="Opened",
                    used=150.0,
                    first_used="2026-12-02T22:21:21Z",
                    comment="Tangled once",
                    extra={"omnichest_bought": "2026-11-20T00:00:00Z", "omnichest_shop": "3DJake"},
                ),
                _spool(2, f),
            ],
        )
    ).rows[0]

    assert row.anything_more and row.maker_page_linked and row.comment == "Prints best at 240"
    opened, unopened = row.spools_more
    assert opened.heading == "Opened spool"
    assert opened.parts == [
        ("bought", "2026-11-20T00:00:00Z", "at 3DJake"),
        ("opened", "2026-12-02T22:21:21Z", ""),
        ("“Tangled once”", "", ""),
    ]
    assert not unopened.anything


def test_a_makers_page_is_a_link_only_over_http():
    f = _filament(1, "A", extra={"omnichest_url": "javascript:alert(1)"})
    row = filament_list.build(_inventory([f], [_spool(1, f)])).rows[0]

    assert row.maker_page == "javascript:alert(1)" and not row.maker_page_linked


def test_what_this_spoolman_lacks_is_named():
    """A Spoolman with no fields of its own; one without the setup."""
    f = _filament(1, "A")
    lacking = filament_list.build(_inventory([f], [_spool(1, f)], spool_fields=()))
    fieldless = filament_list.build(
        _inventory([f], [_spool(1, f, state="")], filament_fields=(), spool_fields=(), keeps_fields=False)
    )

    assert lacking.missing_fields == ("State", "Format", "Dry first", "Shop", "Date bought", "Emptied")
    assert fieldless.missing_fields == () and not fieldless.keeps_fields


# --- the full read ------------------------------------------------------------


def test_the_full_read_asks_six_things_and_writes_nothing(fake_spoolman):
    server = fake_spoolman()
    f = _filament(1, "A")
    server.filaments = [f]
    server.spools = [_spool(1, f), _spool(2, f, archived=True)]
    server.fields = {"filament": list(_fields("filament")), "spool": list(_fields("spool"))}

    inventory = spoolman.read_inventory(server.url)

    assert [(path, query) for _, path, query, _ in server.requests] == [
        ("/api/v1/info", {}),
        ("/api/v1/filament", {}),
        ("/api/v1/spool", {"allow_archived": "true"}),
        ("/api/v1/field/filament", {}),
        ("/api/v1/field/spool", {}),
        ("/api/v1/setting/currency", {}),
    ]
    assert server.writes == []
    assert inventory.version == "0.27.1" and inventory.currency == "EUR" and inventory.keeps_fields
    assert [s["id"] for s in inventory.spools] == [1, 2]


def test_a_spoolman_that_keeps_no_fields_is_read_all_the_same(fake_spoolman):
    server = fake_spoolman()
    server.fields = {}
    server.override["/api/v1/setting/currency"] = (404, b'{"detail": "Not Found"}')

    inventory = spoolman.read_inventory(server.url)

    assert not inventory.keeps_fields and inventory.filament_fields == () and inventory.currency == ""


def test_a_failed_part_fails_the_read(fake_spoolman):
    server = fake_spoolman()
    server.override["/api/v1/spool"] = (500, b"{}")

    with pytest.raises(spoolman.SpoolmanError) as caught:
        spoolman.read_inventory(server.url)
    assert caught.value.status == 500


# --- the search box ------------------------------------------------------


def _terms(raw):
    return [(term.key, term.text, term.negated) for term in parse(raw).terms]


def test_the_box_reads_the_pack_lists_grammar_with_the_filaments_keys():
    """Words, keys, a leading `!`, `!!` for a value that starts with one, a
    quoted value as one term, and keys in any case."""
    assert _terms('pla Brand:"Bambu Lab" !silk name:!matte where:ams in:x') == [
        ("", "pla", False),
        ("brand", "Bambu Lab", False),
        ("", "silk", True),
        ("name", "matte", True),
        ("where", "ams", False),
    ]
    assert parse("in:x foo:bar !").unrecognized == ["in:x", "foo:bar", "!"]
    assert _terms("!!new state:!!odd") == [("", "!new", False), ("state", "!odd", False)]
    # A key with nothing after it is a word, as on the pack list.
    assert _terms("brand:") == [("", "brand:", False)]


def test_dry_takes_yes_or_no_and_a_bang_names_the_other():
    """As `fav:` on the pack list: two values, so `dry:!yes` is `dry:no`."""
    assert _terms("dry:yes dry:!yes dry:TRUE dry:!no dry:0") == [
        ("dry", "yes", False), ("dry", "no", False), ("dry", "yes", False), ("dry", "yes", False), ("dry", "no", False),
    ]  # fmt: skip
    assert parse("dry:maybe").unrecognized == ["dry:maybe"]
    assert (parse("dry:yes").dry, parse("dry:no").dry, parse("").dry, parse("dry:yes dry:no").dry) == (
        True, False, None, None,
    )  # fmt: skip


def test_a_diameter_is_named_with_or_without_its_millimetres():
    assert _terms('diameter:1.75 diameter:1.75mm diameter:"2.85 MM"') == [
        ("diameter", "1.75", False), ("diameter", "1.75", False), ("diameter", "2.85", False),
    ]  # fmt: skip
    assert parse("diameter:mm").unrecognized == ["diameter:mm"]


def test_exact_keys_name_the_whole_value_and_the_rest_match_anywhere():
    """`material:pla` is PLA and not PLA+; `name:` and the words on their
    own match anywhere; wildcards either way; case ignored."""
    material = parse("material:pla").terms[0]
    assert material.holds_for("PLA") and not material.holds_for("PLA+")
    assert parse("material:pla*").terms[0].holds_for("PLA+")
    assert parse("material:p?a").terms[0].holds_for("pla")
    assert not parse("material:!pla").terms[0].holds_for("PLA")
    assert parse("material:!pla").terms[0].holds_for("")
    name = parse("name:matte*violet").terms[0]
    assert name.holds_for("Bambu Matte  Violet PLA") and not name.holds_for("Violet Matte")
    assert parse("hyper.speed").terms[0].holds_for_any(["Hyper.Speed"])
    assert not parse("hyper.speed").terms[0].holds_for_any(["HyperXspeed"])


def test_no_term_the_box_keeps_holds_a_worker():
    """The 500 characters the box keeps, every one a wildcard's piece,
    against a long comment: matched at once, as nothing backtracks."""
    term = parse("*a" * 249 + "b").terms[0]
    started = time.monotonic()
    assert not term.holds_for_any(["a" * 5000])
    assert time.monotonic() - started < 1


def _stock():
    ams = _filament(1, "Basic Black", extra={"omnichest_dry_first": True})
    plus = _filament(2, "Tough", material="PLA+", brand="Eryone", comment="Prints hot")
    wide = _filament(3, "Wide", material="PETG", brand="Eryone", diameter=2.85)
    spools = [
        _spool(10, ams, state="Opened", used=340.0, location="AMS 1", extra={"omnichest_shop": "3DJake"}),
        _spool(11, ams, state="Ordered", extra={"omnichest_shop": "3DJake"}),
        _spool(12, ams, state="Ordered", extra={"omnichest_shop": "Amazon"}),
        _spool(20, plus, state="Unopened", fmt="Refill", comment="Tangled once"),
        _spool(21, plus, archived=True, location="Bin"),
        _spool(30, wide, state="Unopened"),
    ]
    return _inventory([ams, plus, wide], spools)


def _shown(raw):
    return {row.filament_id: _lines(row) for row in filament_list.build(_stock(), query=parse(raw)).rows}


def test_the_spool_keys_narrow_a_rows_lines_and_2x_counts_what_is_left():
    """Two Ordered spools alike but for their shop are "2×"; `shop:`
    leaves one of them, and a row with no spool left goes."""
    assert _shown("state:!empty")[1] == [(1, "Opened", "660 g", "Spool"), (2, "Ordered", "1,000 g", "Spool")]
    assert _shown("shop:3djake") == {1: [(1, "Opened", "660 g", "Spool"), (1, "Ordered", "1,000 g", "Spool")]}
    assert _shown("state:ordered shop:!jake") == {1: [(1, "Ordered", "1,000 g", "Spool")]}
    assert _shown("format:refill") == {2: [(1, "Unopened", "1,000 g", "Refill")]}
    assert _shown("where:ams") == {1: [(1, "Opened", "660 g", "Spool")]}
    assert _shown("where:!ams state:!empty") == {
        1: [(2, "Ordered", "1,000 g", "Spool")], 2: [(1, "Unopened", "1,000 g", "Refill")],
        3: [(1, "Unopened", "1,000 g", "Spool")],
    }  # fmt: skip


def test_dry_first_on_the_filament_counts_for_each_of_its_spools():
    assert set(_shown("dry:yes")) == {1}
    assert set(_shown("dry:no state:!empty")) == {2, 3}


def test_the_filament_keys_keep_or_drop_the_whole_row():
    assert set(_shown("material:pla")) == {1}
    assert set(_shown("material:pla*")) == {1, 2}
    assert set(_shown('brand:"bambu lab"')) == {1}
    assert set(_shown("brand:!eryone")) == {1}
    assert set(_shown("color:!black")) == {1, 2, 3}
    # The key's name before the American spelling.
    assert set(_shown("colour:!black")) == {1, 2, 3}
    assert set(_shown("diameter:2.85")) == {3}
    assert set(_shown("diameter:1.75mm")) == {1, 2}
    assert set(_shown("name:black")) == {1}


def test_a_word_on_its_own_finds_a_row_by_any_field_and_keeps_its_lines():
    """Brand, name, material, colour, format, where, shop, the comments
    and a household's own text fields; a word narrows no line."""
    assert _shown("amazon") == {1: [(1, "Opened", "660 g", "Spool"), (2, "Ordered", "1,000 g", "Spool")]}
    assert set(_shown("hot")) == {2} and set(_shown("tangled")) == {2} and set(_shown("refill")) == {2}
    assert set(_shown("ams")) == {1}
    assert set(_shown("!eryone")) == {1}
    # The spools the spool keys leave are what it looks at: Bin is where
    # an Empty spool was, which state:!empty leaves out.
    assert _shown("bin state:!empty") == {} and set(_shown("bin")) == {2}


def test_a_word_finds_a_households_own_text_and_choice_fields_and_not_its_numbers():
    finish = {"key": "finish", "name": "Finish", "field_type": "choice", "choices": ["Matte", "Silk"]}
    lot = {"key": "lot", "name": "Lot", "field_type": "integer"}
    matte = _filament(1, "Violet", extra={"finish": "Matte", "lot": 4711})
    other = _filament(2, "Plain", material="PETG")
    inventory = _inventory(
        [matte, other], [_spool(1, matte), _spool(2, other)], filament_fields=_fields("filament", finish, lot)
    )

    assert [row.filament_id for row in filament_list.build(inventory, query=parse("matte")).rows] == [1]
    assert filament_list.build(inventory, query=parse("4711")).rows == []


def test_no_search_shows_a_filament_with_no_spool():
    lone = _filament(9, "Lone")
    assert filament_list.build(_inventory([lone], []), query=parse("")).rows == []


def test_the_controls_offer_everything_read_and_leave_out_one_value():
    """Material, Colour and Brand count filaments, State counts spools,
    Empty among them; Colour in the families' order, State in the lines'.
    A control with one value to offer is left out."""
    blue = _filament(4, "Sky", extra={"omnichest_color_family": "Blue"})
    black = _filament(5, "Ink", material="PETG", extra={"omnichest_color_family": "Black"})
    odd = _filament(6, "Odd", material="ASA", extra={"omnichest_color_family": "Teal"})
    lone = _filament(7, "Lone", material="TPU", extra={"omnichest_color_family": "Gold"})
    listing = filament_list.build(
        _inventory(
            [blue, black, odd, lone],
            [_spool(1, blue, state="Opened", used=5.0), _spool(2, blue, archived=True),
             _spool(3, black, state="Ordered"), _spool(4, odd, state="Ordered")],
        )
    )  # fmt: skip

    controls = {c.key: [(o.value, o.count) for o in c.options] for c in listing.controls}
    assert list(controls) == ["material", "color", "state"]
    assert controls["material"] == [("ASA", 1), ("PETG", 1), ("PLA", 1)]
    assert controls["color"] == [("Black", 1), ("Blue", 1), ("Teal", 1)]
    assert controls["state"] == [("Opened", 1), ("Ordered", 2), (EMPTY, 1)]
    assert listing.dry_control is False


def test_dry_first_is_offered_when_some_spools_have_it_and_some_do_not():
    assert filament_list.build(_stock()).dry_control is True


def test_a_control_shows_what_the_box_holds_or_says_it_cannot():
    state = filament_list.Control("state", "State", (filament_list.Option("Opened", 1), filament_list.Option(EMPTY, 1)))
    material = filament_list.Control("material", "Material", (filament_list.Option("PLA", 2),))

    assert state.picked(parse("state:!empty")) == filament_list.ALL_BUT_EMPTY
    assert state.picked(parse("state:opened")) == "Opened"
    assert state.picked(parse("pla")) == ""
    assert state.picked(parse("state:!opened")) is None
    assert material.picked(parse("material:pla*")) is None
    assert material.picked(parse("material:pla material:petg")) is None
    assert material.picked(parse("material:abs")) is None
    assert filament_list.Option("!New", 1).written == "!!New"


# --- By color family -----------------------------------------------------------


def test_by_colour_family_heads_the_setups_families_in_order_others_after_and_unknown_last():
    """The setup's families in its order, a household's own after them A
    to Z, and the filaments with none under "Unknown", last, a family
    named Unknown with them. Each heading keeps the List's order."""
    families = {
        1: "Blue", 2: "Black", 3: "Navy", 4: None, 5: "unknown", 6: "Black", 7: "Amber",
    }  # fmt: skip
    filaments = [
        _filament(fid, f"F{fid}", material="PETG" if fid == 6 else "PLA",
                  extra={"omnichest_color_family": family} if family else None)
        for fid, family in families.items()
    ]  # fmt: skip
    spools = [_spool(fid, f) for fid, f in zip(families, filaments, strict=True)]
    listing = filament_list.build(_inventory(filaments, spools))

    assert [(f.name, [row.filament_id for row in f.rows]) for f in listing.families] == [
        ("Black", [6, 2]),
        ("Blue", [1]),
        ("Amber", [7]),
        ("Navy", [3]),
        (filament_list.UNKNOWN, [4, 5]),
    ]
    assert filament_list.build(_inventory(filaments, [_spool(1, filaments[0])]), query=parse("navy")).families == []


def test_a_card_writes_the_fields_the_one_value_rule_keeps_less_its_headings():
    """The line under a card's name holds the filament's columns the
    rule keeps but Name and Colour, which head the card and its family;
    each spool line, the spool's columns but Spools."""
    listing = filament_list.build(_stock())

    assert [c.key for c in listing.columns] == [
        "brand", "name", "material", "format", "diameter", "spools", "where",
    ]  # fmt: skip
    assert [c.key for c in listing.card_facts] == ["brand", "material", "diameter"]
    assert [c.key for c in listing.card_spool_facts] == ["format", "where"]
    assert listing.currency == "EUR"


# --- Export ----------------------------------------------------------------------

BUCHAREST = ZoneInfo("Europe/Bucharest")


def _exported(inventory, raw="state:!empty", where=UTC):
    listing = filament_list.build(inventory, query=parse(raw))
    return filament_export.table(listing, listing.rows, where)


def test_export_writes_a_row_per_spool_its_columns_named_as_the_page_names_them():
    """"2×" is two rows, each with its own shop; the Spools cell is
    State, Weight left and Dry first; numbers plain, their unit in the
    heading. A column holding one value throughout stays (Net weight,
    Colour hex); one empty for every spool goes (Colour, Price, the
    maker's page, the dates), and so does the Spoolman column."""
    headings, body = _exported(_stock())

    assert headings == [
        "Brand", "Name", "Material", "Color hex", "Format", "Diameter (mm)", "Net weight (g)", "State",
        "Weight left (g)", "Dry first", "Where", "Shop", "Filament comment", "Spool comment",
    ]  # fmt: skip
    assert body == [
        ["Eryone", "Wide", "PETG", "000000", "Spool", "2.85", "1000", "Unopened", "1000", "", "", "", "", ""],
        ["Bambu Lab", "Basic Black", "PLA", "000000", "Spool", "1.75", "1000", "Opened", "660", "Yes", "AMS 1",
         "3DJake", "", ""],
        ["Bambu Lab", "Basic Black", "PLA", "000000", "Spool", "1.75", "1000", "Ordered", "1000", "Yes", "",
         "3DJake", "", ""],
        ["Bambu Lab", "Basic Black", "PLA", "000000", "Spool", "1.75", "1000", "Ordered", "1000", "Yes", "",
         "Amazon", "", ""],
        ["Eryone", "Tough", "PLA+", "000000", "Refill", "1.75", "1000", "Unopened", "1000", "", "", "",
         "Prints hot", "Tangled once"],
    ]  # fmt: skip


def test_export_writes_the_spools_the_search_leaves():
    """The spool keys narrow the rows as they narrow the lines; an empty
    box writes the Empty spool too, with no weight."""
    _, body = _exported(_stock(), "shop:amazon")
    assert [line[1] for line in body] == ["Basic Black"] and "Amazon" in body[0]

    headings, body = _exported(_stock(), "")
    empty = [line for line in body if line[headings.index("State")] == EMPTY]
    assert len(body) == 6 and len(empty) == 1
    assert empty[0][headings.index("Weight left (g)")] == "" and empty[0][headings.index("Where")] == "Bin"


def test_export_writes_each_moment_as_the_day_it_falls_on_where_the_reader_is():
    """The page writes a date in the reader's time zone, and so does the
    file: 22:24 UTC on 2 December is 3 December in Bucharest. A household's
    own number is written plainly, its date as a day, its yes as Yes."""
    filament = _filament(1, "Night", extra={"lot": 1234.5, "checked": "2026-12-02T23:10:00Z", "glows": True})
    spool = _spool(10, filament, state="Opened", used=10.5, price=1234.5, first_used="2026-12-02T22:24:48Z",
                   extra={"omnichest_bought": "2026-11-30", "omnichest_emptied": "2026-12-04T09:03:56"})  # fmt: skip
    inventory = _inventory(
        [filament], [spool],
        filament_fields=_fields("filament", {"key": "lot", "name": "Lot", "field_type": "float"},
                                {"key": "checked", "name": "Checked", "field_type": "datetime"},
                                {"key": "glows", "name": "Glows", "field_type": "boolean"}),
    )  # fmt: skip

    for where, day in ((UTC, "2026-12-02"), (BUCHAREST, "2026-12-03")):
        headings, body = _exported(inventory, where=where)
        written = dict(zip(headings, body[0], strict=True))
        assert written["First used"] == day and written["Checked"] == day
        assert written["Date bought"] == "2026-11-30" and written["Emptied"] == "2026-12-04"
        assert written["Lot"] == "1234.5" and written["Price (EUR)"] == "1234.5" and written["Glows"] == "Yes"
        assert written["Weight left (g)"] == "989.5"

    assert filament_export.day_of("not a date", BUCHAREST) == "not a date"
    assert filament_export.number(1000.0) == "1000" and filament_export.number(0.1) == "0.1"


def test_a_weight_the_line_does_not_know_is_written_as_the_line_says_it():
    """An Opened spool with nothing used is "not known", an Ordered one
    with no weight anywhere "full"."""
    weightless = _filament(2, "Bare", weight=None)
    inventory = _inventory(
        [weightless], [_spool(20, weightless, state="Opened"), _spool(21, weightless, state="Ordered")]
    )
    headings, body = _exported(inventory)
    assert [line[headings.index("Weight left (g)")] for line in body] == [NOT_KNOWN, FULL]


def test_with_no_spool_to_write_every_heading_stays():
    headings, body = _exported(_stock(), "nothing-like-it")
    assert body == [] and headings[:3] == ["Brand", "Name", "Material"] and "Spool comment" in headings


def test_the_zone_is_the_browsers_else_the_servers():
    assert filament_export.zone("Europe/Bucharest") == BUCHAREST
    server = datetime.now().astimezone().utcoffset()
    for name in ("", "Nowhere/Land", "../etc/passwd", None):
        assert datetime.now(filament_export.zone(name)).utcoffset() == server, name
    assert filament_export.filename(datetime(2026, 12, 4).date()) == "filaments-2026-12-04.csv"


# --- the page -----------------------------------------------------------------


@pytest.fixture
def config(tmp_path):
    config = Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
        render_after_run=False,
    )
    config.config_path.mkdir(parents=True)
    conn = library_db.connect(config.database_path)
    library_db.initialize_schema(conn)
    conn.close()
    return config


def _stocked(server):
    bambu = _filament(62, "Black", material="ABS")
    eryone = _filament(
        41, "Dark Purple", brand="Eryone", colour="4B2A6B", extra={"omnichest_url": "https://example.com/purple"}
    )
    server.filaments = [bambu, eryone, _filament(7, "Left behind")]
    server.spools = [
        _spool(64, bambu, state="Ordered"),
        _spool(65, bambu, state="Ordered"),
        _spool(30, eryone, state="Opened", used=900.0, location="Dryer"),
        _spool(31, eryone, archived=True),
    ]
    server.fields = {"filament": list(_fields("filament")), "spool": list(_fields("spool"))}


@pytest.fixture
def served(config, fake_spoolman):
    """A server whose Spoolman address is the fake's, its heartbeat
    stopped after its first check so each test checks by hand."""
    server = fake_spoolman()
    _stocked(server)
    app = create_app(dataclasses.replace(config, spoolman_url=server.url))
    with TestClient(app) as client:
        app.state.spoolman_watch.stop()
        _login(client)
        yield client, app, server


def _words(page: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", "", page)).split())


def _menu(page: str) -> str:
    return re.search(r'<nav class="site-menu-list".*?</nav>', page, re.S).group(0)


def _table(page: str) -> str:
    match = re.search(r'<table class="print-jobs filament-list">.*?</table>', page, re.S)
    assert match, "no list on the page"
    return match.group(0)


def _line(page: str) -> str:
    return re.search(r'<div id="spoolman-line".*?</div>', page, re.S).group(0)


def _down(app, server):
    """Spoolman off, as the heartbeat counts it: two misses in a row."""
    server.override["/api/v1/health"] = (503, b"{}")
    server.override["/api/v1/info"] = (503, b"{}")
    app.state.spoolman_watch.check()
    app.state.spoolman_watch.check()


def _up(app, server):
    server.override.clear()
    app.state.spoolman_watch.check()


def test_with_no_address_the_menu_offers_filaments_to_admins_alone(config):
    with TestClient(create_app(config)) as client:
        _login(client)
        page = client.get("/filaments").text
        assert '<a href="/filaments">Filaments</a>' in _menu(page)
        menu = _menu(page)
        assert menu.index('href="/prints"') < menu.index('href="/filaments"') < menu.index('href="/printers"')
        assert "No Spoolman is connected yet." in _words(page)
        assert 'href="/admin/settings#setting-spoolman"' in page

        _viewer(client, config)
        page = client.get("/filaments").text
        assert 'href="/filaments"' not in _menu(page)
        assert "No Spoolman is connected, so there is no filament to list. An admin connects one." in _words(page)
        assert "/admin/settings" not in page


def test_with_an_address_everyone_has_the_menu_item(served, config):
    client, _, _ = served
    _viewer(client, config)

    assert '<a href="/filaments">Filaments</a>' in _menu(client.get("/packs").text)


def test_the_page_lists_the_spools_and_counts_everything_read(served):
    client, _, server = served
    server.requests.clear()

    page = client.get("/filaments").text

    words = _words(page)
    assert "F: 3, S: 4" in words
    assert "3 filaments and 4 spools read from your Spoolman 0.27.1. 1 filament with no spool is not shown." in words
    assert "2 matching." in words
    table = _words(_table(page))
    assert "2× Ordered 1,000 g" in table and "Opened 100 g" in table and "Left behind" not in table
    assert "Empty" not in table
    assert server.writes == []
    assert {path for _, path, _, _ in server.requests} >= {"/api/v1/filament", "/api/v1/spool"}


def test_an_admin_has_the_spoolman_column_and_a_plain_user_does_not(served, config):
    client, _, server = served

    table = _table(client.get("/filaments").text)
    assert f'href="{server.url}/filament/show/62"' in table
    assert f'href="{server.url}/spool/show/64"' in table and f'href="{server.url}/spool/show/65"' in table
    assert re.search(r">Spools <a [^>]*>#64</a> <a [^>]*>#65</a>", table)

    _viewer(client, config)
    table = _table(client.get("/filaments").text)
    assert "/show/" not in table and "Spoolman</a>" not in table


def test_headings_sort_and_refresh_keeps_the_order(served):
    client, _, _ = served

    page = client.get("/filaments?sort=brand").text

    assert 'href="/filaments?sort=-brand"' in page and 'aria-sort="ascending"' in page
    assert re.search(r'<a class="chip" href="/filaments\?sort=brand"[^>]*>Refresh</a>', page)
    names = re.findall(r'<td class="filament-one">(Black|Dark Purple)</td>', _table(page))
    assert names == ["Black", "Dark Purple"]
    names = re.findall(
        r'<td class="filament-one">(Black|Dark Purple)</td>', _table(client.get("/filaments?sort=-brand").text)
    )
    assert names == ["Dark Purple", "Black"]


def test_what_spoolman_holds_is_shown_as_text(served):
    client, _, server = served
    sly = _filament(
        5, "<script>alert(1)</script>", brand="O'Neil & Sons", extra={"omnichest_url": 'https://example.com/"><b>'}
    )
    server.filaments.append(sly)
    server.spools.append(_spool(5, sly))

    page = client.get("/filaments").text

    assert "<script>alert(1)" not in page and "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "O&#39;Neil &amp; Sons" in page
    assert 'href="https://example.com/&#34;&gt;&lt;b&gt;"' in page


def test_spoolman_gone_quiet_shows_the_copy_without_asking(served):
    """The copy at once, with when it was read, under the moment
    Spoolman stopped answering."""
    client, app, server = served
    client.get("/filaments")
    _down(app, server)
    server.requests.clear()

    page = client.get("/filaments").text

    assert [path for _, path, _, _ in server.requests] == []
    line = _words(_line(page))
    assert re.fullmatch(r"Spoolman stopped answering at \S+\. The list shows what it held at \S+\.", line)
    assert "2× Ordered" in _words(_table(page))


def test_with_no_copy_the_page_says_only_that_spoolman_does_not_answer(served):
    client, app, server = served
    _down(app, server)

    page = client.get("/filaments").text

    assert re.fullmatch(r"Spoolman stopped answering at \S+\.", _words(_line(page)))
    assert "filament-list" not in page and "F: " not in page


def test_a_failed_read_before_the_heartbeat_counts_it_says_why(served):
    client, _, server = served
    client.get("/filaments")
    server.override["/api/v1/spool"] = (500, b"{}")

    page = client.get("/filaments").text

    assert re.fullmatch(
        r"Spoolman answered with an error \(HTTP 500\)\. The list shows what it held at \S+\.", _words(_line(page))
    )
    assert "filament-list" in page


@pytest.mark.parametrize(
    "status, said",
    [
        (401, "Spoolman asks for a login, which the tool cannot give."),
        (404, "Something answers at Spoolman's address, but not as Spoolman does."),
    ],
)
def test_an_answer_that_is_not_spoolmans_is_said(served, status, said):
    client, _, server = served
    server.override["/api/v1/info"] = (status, b"{}")

    assert _words(_line(client.get("/filaments").text)) == said


def test_the_line_follows_the_heartbeat_while_the_list_stays(served):
    """Stopped, then answers again with Refresh; nothing while Spoolman
    answers and the page has said nothing."""
    client, app, server = served
    page = client.get("/filaments?sort=brand").text
    url = html.unescape(re.search(r'id="spoolman-line"[^>]*hx-get="([^"]+)"', page).group(1))
    assert url.startswith("/filaments/line?read=") and "said=" not in url

    quiet = client.get(url)
    assert quiet.status_code == 200 and _words(quiet.text) == ""

    _down(app, server)
    down = client.get(url).text
    assert re.fullmatch(r"Spoolman stopped answering at \S+\. The list shows what it held at \S+\.", _words(down))
    url = html.unescape(re.search(r'hx-get="([^"]+)"', down).group(1))
    assert "said=down" in url

    server.override.clear()
    app.state.spoolman_watch.check()
    back = client.get(url).text
    assert _words(back) == "Spoolman answers again. Refresh"
    assert '<a href="/filaments?sort=brand">Refresh</a>' in back
    url = html.unescape(re.search(r'hx-get="([^"]+)"', back).group(1))
    assert _words(client.get(url).text) == "Spoolman answers again. Refresh"


def _line_url(page: str) -> str:
    return html.unescape(re.search(r'id="spoolman-line"[^>]*hx-get="([^"]+)"', page).group(1))


def test_a_list_that_fails_while_the_health_check_answers_keeps_its_sentence(served):
    """Spoolman's health check answers while its list does not, as when
    its database is locked. The line keeps the page's sentence until
    Refresh: *answers again* follows only the heartbeat's own *stopped
    answering*."""
    client, app, server = served
    watch = app.state.spoolman_watch
    client.get("/filaments")
    server.override["/api/v1/spool"] = (500, b"{}")
    watch.check()
    assert watch.answering(server.url) and watch.last_answered(server.url)

    page = client.get("/filaments?sort=brand").text
    said = r"Spoolman answered with an error \(HTTP 500\)\. The list shows what it held at \S+\."
    assert re.fullmatch(said, _words(_line(page)))
    url = _line_url(page)
    for _ in range(3):
        watch.check()
        line = client.get(url)
        assert line.status_code == 204, _words(line.text)
    assert "said=problem" in url and "sort=brand" in url

    _down(app, server)
    down = client.get(url).text
    assert re.fullmatch(r"Spoolman stopped answering at \S+\. The list shows what it held at \S+\.", _words(down))
    _up(app, server)
    assert _words(client.get(_line_url(down)).text) == "Spoolman answers again. Refresh"


def test_a_read_that_fails_after_one_miss_keeps_its_sentence_when_the_next_check_answers(served):
    """One miss is not *stopped answering*, so its answer is not
    *answers again*."""
    client, app, server = served
    client.get("/filaments")
    server.override["/api/v1/health"] = (503, b"{}")
    server.override["/api/v1/info"] = (503, b"{}")
    app.state.spoolman_watch.check()

    page = client.get("/filaments").text
    said = r"Spoolman answered with an error \(HTTP 503\)\. The list shows what it held at \S+\."
    assert re.fullmatch(said, _words(_line(page)))
    url = _line_url(page)
    _up(app, server)
    line = client.get(url)
    assert line.status_code == 204, _words(line.text)
    assert "said=problem" in url


def test_one_miss_keeps_what_the_line_says(served):
    client, app, server = served
    server.override["/api/v1/health"] = (503, b"{}")
    app.state.spoolman_watch.check()

    assert client.get("/filaments/line?said=down").status_code == 204
    assert client.get("/filaments/line?said=problem").status_code == 204
    assert client.get("/filaments/line").status_code == 204


def test_the_line_takes_no_moment_that_is_not_one(served):
    client, app, server = served
    _down(app, server)

    line = client.get("/filaments/line?read=%3Cb%3E").text

    assert "<b>" not in line and "The list shows" not in line


def test_spoolmans_warning_links_to_the_filaments_page_for_everyone(served, config):
    """Now that the page exists."""
    client, app, server = served
    _down(app, server)
    _viewer(client, config)

    bar = re.search(r'<span class="tool-warnings-list".*?</span>\s*</span>', client.get("/packs").text, re.S).group(0)

    assert '<a href="/filaments">Spoolman has not answered since <time' in bar


# --- the search box on the page -------------------------------------------


def _box(page: str) -> str:
    return html.unescape(re.search(r'<input type="search" name="q" value="([^"]*)"', page).group(1))


def _picked(page: str, key: str) -> str:
    select = re.search(rf'<select id="filament-{key}-select".*?</select>', page, re.S).group(0)
    return _words(re.search(r"<option [^>]*selected[^>]*>[^<]*</option>", select).group(0))


def _went_to(response) -> dict[str, str]:
    assert response.status_code == 303
    url = urlsplit(response.headers["location"])
    assert url.path == "/filaments"
    return {key: values[0] for key, values in parse_qs(url.query, keep_blank_values=True).items()}


def test_the_box_opens_with_state_not_empty_and_the_controls_under_it(served):
    """The box, the controls with one value or more to offer, Reset and
    Refresh, then "2 matching." over the list."""
    client, _, _ = served

    page = client.get("/filaments").text

    assert _box(page) == "state:!empty"
    assert 'hx-select="#filaments"' in page and 'hx-select-oob="#filament-counts,#filament-controls"' in page
    assert re.findall(r'<select id="filament-(\w+)-select"', page) == ["material", "brand", "state"]
    assert _picked(page, "material") == "All" and _picked(page, "state") == "All but Empty"
    assert "ABS (1)" in page and "Bambu Lab (1)" in page and f"{EMPTY} (1)" in page
    assert "Dry first</label>" not in page
    assert re.search(r'<a class="chip" href="/filaments"[^>]*>Reset</a>', page)
    controls = _words(re.search(r'<div id="filament-controls".*?</div>(?=\s*<div id="filaments")', page, re.S).group(0))
    assert controls == (
        "Material All ABS (1) PLA (1) Go Brand All Bambu Lab (1) Eryone (1) Go "
        f"State All All but Empty Opened (1) Ordered (2) {EMPTY} (1) Go Reset Refresh Export"
    )
    words = _words(page)
    assert words.index("Refresh") < words.index("2 matching.")
    assert "Empty" not in _words(_table(page))


def test_an_empty_box_shows_everything_the_empty_spools_too(served):
    client, _, _ = served

    page = client.get("/filaments?q=").text

    assert _box(page) == "" and _picked(page, "state") == "All"
    assert "Opened 100 g Empty" in _words(_table(page))
    assert "2 matching." in _words(page)


def test_a_control_writes_its_key_into_the_box_and_keeps_the_rest(served):
    """Each control sends its own value, folded into the box, and the
    page answers with the address that holds it."""
    client, _, _ = served

    def chose(**params):
        return _went_to(client.get("/filaments", params=params, follow_redirects=False))

    assert chose(q="state:!empty", material="ABS") == {"q": "state:!empty material:ABS"}
    assert chose(q="pla", brand="Bambu Lab", sort="brand") == {"q": 'pla brand:"Bambu Lab"', "sort": "brand"}
    assert chose(q="state:!empty material:ABS", material="") == {}
    assert chose(q="state:!empty", state="") == {"q": ""}
    assert chose(q="", state="!empty") == {}
    assert chose(q="state:!empty", dry="yes") == {"q": "state:!empty dry:yes"}
    # With no box in the address, the box as it opens.
    assert chose(state="Opened") == {"q": "state:Opened"}

    page = client.get("/filaments", params={"q": "material:ABS"}).text
    assert _picked(page, "material") == "ABS (1)"
    assert "Black" in _words(_table(page)) and "Dark Purple" not in _words(_table(page))
    assert "1 matching." in _words(page)


def test_the_dry_first_box_ticks_for_dry_yes_and_unticks_by_taking_it_out(served):
    client, _, server = served
    dry = _filament(8, "Damp", extra={"omnichest_dry_first": True})
    server.filaments.append(dry)
    server.spools.append(_spool(80, dry))

    page = client.get("/filaments").text
    assert re.search(r'name="dry" value="yes">\s*<label class="filament-dry-control"><input type="checkbox"\s', page)

    page = client.get("/filaments", params={"q": "dry:yes"}).text
    assert re.search(r'name="dry" value="">\s*<label class="filament-dry-control"><input type="checkbox" checked', page)
    assert _went_to(client.get("/filaments", params={"q": "dry:yes", "dry": ""}, follow_redirects=False)) == {"q": ""}


def test_a_term_a_control_cannot_show_reads_as_typed(served):
    client, _, _ = served

    page = client.get("/filaments", params={"q": "material:!abs state:opened"}).text

    assert _picked(page, "material") == "As typed"
    assert _picked(page, "state") == "Opened (1)"
    assert _words(_table(page)).count("Dark Purple") == 1


def test_what_the_box_does_not_understand_is_named(served):
    client, _, _ = served

    page = client.get("/filaments", params={"q": "foo:bar dry:maybe eryone"}).text

    assert "Not understood, ignored: foo:bar, dry:maybe" in _words(page)
    assert "1 matching." in _words(page)


def test_every_address_the_page_writes_keeps_the_search_and_the_order(served):
    client, app, server = served

    page = html.unescape(client.get("/filaments", params={"q": "eryone", "sort": "brand"}).text)

    assert 'href="/filaments?q=eryone&sort=-brand"' in page
    assert re.search(r'<a class="chip" href="/filaments\?q=eryone&sort=brand"[^>]*>Refresh</a>', page)
    assert re.search(r'<a class="chip" href="/filaments\?sort=brand"[^>]*>Reset</a>', page)
    assert '<input type="hidden" name="sort" value="brand">' in page
    url = re.search(r'id="spoolman-line"[^>]*hx-get="([^"]+)"', page).group(1)
    assert parse_qs(urlsplit(url).query)["q"] == ["eryone"]

    _down(app, server)
    url = html.unescape(re.search(r'hx-get="([^"]+)"', client.get(url).text).group(1))
    _up(app, server)
    assert '<a href="/filaments?q=eryone&amp;sort=brand">Refresh</a>' in client.get(url).text


def test_a_search_narrows_the_copy_while_spoolman_does_not_answer(served):
    client, app, server = served
    client.get("/filaments")
    _down(app, server)
    server.requests.clear()

    page = client.get("/filaments", params={"q": "eryone"}).text

    assert server.requests == []
    assert "Spoolman stopped answering" in _words(_line(page))
    assert "Dark Purple" in _words(_table(page)) and "Black" not in _words(_table(page))


def test_a_plain_user_has_the_box_and_the_controls(served, config):
    """Every account's page."""
    client, _, _ = served
    _viewer(client, config)

    page = client.get("/filaments", params={"q": "state:ordered"}).text

    assert _box(page) == "state:ordered" and _picked(page, "state") == "Ordered (2)"
    assert "2× Ordered" in _words(_table(page)) and "1 matching." in _words(page)


# --- the views --------------------------------------------------------


def _cards(page: str) -> str:
    match = re.search(r'<section class="filament-family">.*</section>', page, re.S)
    assert match, "no cards on the page"
    return match.group(0)


def _stored_view(config, name="owner") -> str | None:
    conn = library_db.connect(config.config_path)
    try:
        return conn.execute("SELECT filament_view FROM users WHERE display_name = ?", (name,)).fetchone()[0]
    finally:
        conn.close()


def _families(server):
    """_stocked's, the Bambu Lab ABS in the Black family."""
    bambu = _filament(62, "Black", material="ABS", extra={"omnichest_color_family": "Black"})
    eryone = _filament(41, "Dark Purple", brand="Eryone", colour="4B2A6B")
    server.filaments = [bambu, eryone, _filament(7, "Left behind")]
    server.spools = [
        _spool(64, bambu, state="Ordered"),
        _spool(65, bambu, state="Ordered"),
        _spool(30, eryone, state="Opened", used=900.0, location="Dryer"),
        _spool(31, eryone, archived=True),
    ]


def test_schema_81_gives_every_account_the_list_until_it_chooses(tmp_path):
    conn = library_db.connect(tmp_path / "config")
    library_db.initialize_schema(conn)
    user_id = library_db.add_user(conn, "owner", role="admin")
    conn.execute("ALTER TABLE users DROP COLUMN filament_view")
    conn.execute("PRAGMA user_version = 80")
    conn.commit()

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 81
    assert conn.execute("SELECT filament_view FROM users WHERE id = ?", (user_id,)).fetchone()[0] is None
    library_db.set_filament_view(conn, user_id, "colour")
    library_db.create_session(conn, "t", user_id, "2999-01-01T00:00:00+00:00")
    assert library_db.get_session_with_user(conn, "t")["filament_view"] == "colour"
    with pytest.raises(ValueError):
        library_db.set_filament_view(conn, user_id, "grid")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE users SET filament_view = 'grid' WHERE id = ?", (user_id,))
    conn.close()


def test_the_page_opens_in_the_list_with_the_view_chips_beside_matching(served):
    """The List until the account chooses; the chips sit on the line the
    search redraws, "2 matching." first."""
    client, _, _ = served

    page = client.get("/filaments?q=eryone").text

    assert 'data-view="list"' in page
    assert _words(re.search(r'<div class="filament-under">.*?</div>\s*</div>', page, re.S).group(0)) == (
        "1 matching. View List By color family"
    )
    assert re.search(r'<a class="chip is-on" href="/filaments\?q=eryone&amp;view=list"[^>]*aria-current', page)
    assert 'hx-replace-url="/filaments?q=eryone"' in page
    _table(page)


def test_a_view_chip_keeps_the_view_on_the_account_and_leaves_the_address_as_it_was(served, config):
    """The chip's address names the view; the page keeps it and answers
    with the address the page had, its search and order kept. A view that
    is neither is ignored. A plain user's choice is theirs."""
    client, _, _ = served

    went = _went_to(client.get("/filaments", params={"view": "colour", "q": "eryone", "sort": "-brand"},
                               follow_redirects=False))  # fmt: skip
    assert went == {"q": "eryone", "sort": "-brand"}
    assert _stored_view(config) == "colour"
    page = client.get("/filaments").text
    assert 'data-view="colour"' in page and "filament-list" not in page
    assert _went_to(client.get("/filaments?view=grid", follow_redirects=False)) == {}
    assert _stored_view(config) == "colour"

    _viewer(client, config)
    assert 'data-view="list"' in client.get("/filaments").text
    client.get("/filaments?view=colour")
    assert _stored_view(config, "kid") == "colour"


def test_a_card_shows_its_family_its_lines_and_an_admins_spoolman_links(served, config):
    """The family heads its cards with how many; a card's facts and
    lines drop what the rule drops; an admin's ends on its links, a
    plain user's on its last line."""
    client, _, server = served
    _families(server)
    client.get("/filaments?view=colour")

    page = client.get("/filaments").text

    cards = _words(_cards(page))
    assert cards == (
        "Black 1 Black Bambu Lab · ABS 2× Ordered 1,000 g In Spoolman: filament #62, spools #64 #65 "
        "Unknown 1 Dark Purple Eryone · PLA Opened 100 g Dryer In Spoolman: filament #41, spool #30"
    )
    assert f'href="{server.url}/spool/show/65"' in _cards(page)
    assert '<span title="Where">Dryer</span>' in _cards(page)

    _viewer(client, config)
    client.get("/filaments?view=colour")
    cards = _words(_cards(client.get("/filaments").text))
    assert "Spoolman" not in cards and cards.endswith("Opened 100 g Dryer")


def test_the_search_narrows_the_cards_as_it_does_the_rows(served):
    """The same rows, so the spool keys narrow a card's lines and a
    family with no card left goes."""
    client, _, server = served
    _families(server)
    client.get("/filaments?view=colour")

    page = client.get("/filaments", params={"q": "state:opened"}).text
    assert _words(_cards(page)).startswith("Unknown 1 Dark Purple") and "Black 1" not in page
    assert "1 matching." in _words(page)

    page = client.get("/filaments", params={"q": ""}).text
    assert "Opened 100 g Dryer Empty" in _words(_cards(page))

    page = client.get("/filaments", params={"q": "nothing-like-it"}).text
    assert "0 matching." in _words(page) and "filament-family" not in page


# --- Export, from the page --------------------------------------------


def _csv(response) -> list[list[str]]:
    return list(csv.reader(io.StringIO(response.content.decode("utf-8"))))


def test_export_is_the_last_of_the_row_and_keeps_the_search_and_the_order(served):
    """Reset, Refresh, then Export."""
    client, _, _ = served

    page = client.get("/filaments", params={"q": "eryone", "sort": "-brand"}).text

    controls = _words(re.search(r'<div id="filament-controls".*?</div>(?=\s*<div id="filaments")', page, re.S).group(0))
    assert controls.endswith("Reset Refresh Export")
    assert '<a class="chip filament-export" href="/filaments/export?q=eryone&amp;sort=-brand"' in page
    assert 'href="/filaments/export"' in client.get("/filaments").text


def test_the_pages_answer_whatever_numbers_and_field_keys_spoolman_holds(served, config):
    """A number past a float's range, or a field whose key is a list or an
    object, answered 500 on the List, By color family and Export. Such a
    field is no field; the rest of the page is as it was."""
    client, _, server = served
    server.filaments[0]["weight"] = 10**400
    server.spools[0]["price"] = -(10**400)
    server.spools[2]["remaining_weight"] = 10**400
    server.fields["filament"].append({"key": ["a list"], "name": "Listed", "field_type": "text", "order": 90})
    server.fields["spool"].append({"key": {"an": "object"}, "name": "Object", "field_type": "integer", "order": 91})

    for params in ({}, {"q": "", "sort": "weight"}, {"q": "", "sort": "-price"}):
        page = client.get("/filaments", params=params)
        assert page.status_code == 200 and "Dark Purple" in page.text and "Listed" not in page.text
    assert client.get("/filaments/export", params={"q": ""}).status_code == 200
    client.get("/filaments?view=colour")
    assert _stored_view(config) == "colour"
    page = client.get("/filaments")
    assert page.status_code == 200 and "Dark Purple" in page.text


def test_export_downloads_the_spools_shown_as_plain_csv_named_for_the_readers_day(served):
    """Round 5: comma-separated, UTF-8 with no byte-order mark, lines
    ending CRLF; named for the page and the day where the reader is."""
    client, _, server = served
    server.requests.clear()

    response = client.get("/filaments/export", params={"q": "state:!empty eryone", "tz": "Europe/Bucharest"})

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    today = datetime.now(BUCHAREST).date().isoformat()
    assert response.headers["content-disposition"] == f'attachment; filename="filaments-{today}.csv"'
    assert response.content.startswith(b"Brand,Name,") and response.content.count(b"\r\n") == 2
    headings, *rows = _csv(response)
    assert [dict(zip(headings, row, strict=True))["Name"] for row in rows] == ["Dark Purple"]
    assert dict(zip(headings, rows[0], strict=True))["Maker's page"] == "https://example.com/purple"
    assert "Spoolman" not in response.text and "/show/" not in response.text
    assert {path for _, path, _, _ in server.requests} >= {"/api/v1/filament", "/api/v1/spool"}
    assert server.writes == []


def test_export_follows_the_accounts_view_and_every_account_has_it(served, config):
    """By color family writes its cards' order, family by family; a
    plain user exports as an admin does."""
    client, _, server = served
    _families(server)

    def names():
        headings, *rows = _csv(client.get("/filaments/export", params={"sort": "-material"}))
        return [dict(zip(headings, row, strict=True))["Name"] for row in rows]

    assert names() == ["Dark Purple", "Black", "Black"]
    client.get("/filaments?view=colour")
    assert names() == ["Black", "Black", "Dark Purple"]

    _viewer(client, config)
    assert names() == ["Dark Purple", "Black", "Black"]


def test_export_writes_the_copy_while_spoolman_does_not_answer_and_with_none_goes_to_the_page(served):
    client, app, server = served
    _down(app, server)
    response = client.get("/filaments/export", params={"q": "eryone", "sort": "-brand"}, follow_redirects=False)
    assert _went_to(response) == {"q": "eryone", "sort": "-brand"}

    _up(app, server)
    client.get("/filaments")
    _down(app, server)
    server.requests.clear()
    response = client.get("/filaments/export")
    assert response.status_code == 200 and len(_csv(response)) == 1 + 3
    assert [path for _, path, _, _ in server.requests] == []
