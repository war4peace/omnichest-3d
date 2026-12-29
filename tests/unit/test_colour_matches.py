"""A project's colors matched with the Filament Manager: the colour
difference (colour_difference.py), the three settings, the matching
(webui/colour_matches.py), and the colours pop-up and the model's page
that show it, against a Spoolman that answers as 0.27.1 does."""

from __future__ import annotations

import dataclasses
import html
import re
import sqlite3

import pytest

from tests.unit.test_filaments import _down, _filament, _inventory, _spool
from tests.unit.test_library_walks import _config, _conn
from tests.unit.test_project_colours import _bambu
from omnichest3d import colour_difference, library_db, settings
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.rendering.project_colours import COLOURS, ProjectColour, ProjectReading
from omnichest3d.webui import colour_matches
from omnichest3d.webui.colour_matches import CLOSE, NONE, SAME, SPLIT, Materials


@pytest.fixture(autouse=True)
def no_variable(monkeypatch):
    monkeypatch.delenv(settings.SPOOLMAN_URL.env, raising=False)


# --- how far apart two colours look --------------------------------------------


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        # Sharma, Wu and Dalal (2005), test pairs 1, 2, 3, 7, 14, 16, 21,
        # 23, 25, 26, 30 and 34: the hue's wrap at 0 and 180 degrees among
        # them, and hues more than 180 degrees apart.
        ((50.0, 2.6772, -79.7751), (50.0, 0.0, -82.7485), 2.0425),
        ((50.0, 3.1571, -77.2803), (50.0, 0.0, -82.7485), 2.8615),
        ((50.0, 2.8361, -74.0200), (50.0, 0.0, -82.7485), 3.4412),
        ((50.0, 0.0, 0.0), (50.0, -1.0, 2.0), 2.3669),
        ((50.0, 2.49, -0.001), (50.0, -2.49, 0.0009), 7.1792),
        ((50.0, 2.49, -0.001), (50.0, -2.49, 0.0011), 7.2195),
        ((50.0, 2.5, 0.0), (73.0, 25.0, -18.0), 27.1492),
        ((50.0, 2.5, 0.0), (56.0, -27.0, -3.0), 31.9030),
        ((60.2574, -34.0099, 36.2677), (60.4626, -34.1751, 39.4387), 1.2644),
        ((63.0109, -31.0961, -5.8663), (62.8187, -29.7946, -4.0864), 1.2630),
        ((90.8027, -2.0831, 1.4410), (91.1528, -1.6435, 0.0447), 1.4441),
        ((22.7233, 20.0904, -46.6940), (23.0331, 14.9730, -42.5619), 2.0373),
    ],
)
def test_the_difference_is_ciede2000_as_sharma_tests_it(first, second, expected):
    assert colour_difference.ciede2000(first, second) == pytest.approx(expected, abs=1e-4)
    assert colour_difference.ciede2000(second, first) == pytest.approx(expected, abs=1e-4)


def test_a_colour_code_is_read_as_srgb():
    assert colour_difference.lab("#FFFFFF") == pytest.approx((100.0, 0.0, 0.0), abs=1e-3)
    assert colour_difference.lab("000000") == pytest.approx((0.0, 0.0, 0.0), abs=1e-9)
    assert colour_difference.difference("#000000", "#FFFFFF") == pytest.approx(100.0, abs=1e-3)
    assert colour_difference.difference("#D6001C", "d6001c") == 0.0
    with pytest.raises(ValueError):
        colour_difference.lab("#FFF")


# --- the settings ----------------------------------------------------------------


def test_the_limits_are_differences_from_0_to_100():
    """2 and 10 to start, both on Admin -> Settings."""
    assert settings.COLOUR_SAME.default == 2.0 and settings.COLOUR_CLOSE.default == 10.0
    assert settings.parse_difference(" 2.5 ") == 2.5
    for refused in ("-1", "101", "two", "nan"):
        with pytest.raises(settings.SettingRefused, match="Type a number from 0 to 100"):
            settings.parse_difference(refused)


def test_materials_that_count_as_the_same_are_one_group_a_line():
    """It starts with PLA, PLA+ and Silk; PETG and PET; TPU and FLEX."""
    assert settings.material_lines_text(settings.MATERIALS_ALIKE.default) == "PLA, PLA+, Silk\nPETG, PET\nTPU, FLEX"
    assert settings.parse_material_lines(" PLA ,PLA+,, Silk\n\n PETG, PET \n") == (
        ("PLA", "PLA+", "Silk"),
        ("PETG", "PET"),
    )
    assert settings.parse_material_lines("") == ()
    with pytest.raises(settings.SettingRefused, match="pla \\+ is on two lines"):
        settings.parse_material_lines("PLA, PLA+\nPETG, pla +")


def test_two_materials_are_one_by_name_case_and_spaces_aside_or_by_a_line():
    materials = Materials((("PLA", "PLA+", "Silk"), ("PETG", "PET")))

    assert materials.of("pla +") == materials.of("PLA+") == materials.of("SILK") == materials.of("PLA")
    assert materials.of("PET") == materials.of("petg") != materials.of("PLA")
    assert materials.of("ABS") == "abs" != materials.of("ASA")
    assert materials.label(materials.of("Silk"), "Silk") == "PLA, PLA+, Silk"
    assert materials.label("abs", "ABS") == "ABS"
    assert materials.first_name(materials.of("PET"), "PET") == "PETG"


# --- matching ------------------------------------------------------------------------

RED = "#D6001C"
MATERIALS = Materials(settings.MATERIALS_ALIKE.default)


def _colour(slot, code, *, material="PLA", others="", plates="", together=None, filament=""):
    return {
        "slot": slot,
        "code": code,
        "others": others,
        "material": material,
        "filament": filament or f"Generic {material}",
        "plates": plates,
        "together": together,
    }


def _stock(*rows):
    """Spoolman's filaments, one spool each unless a row says: (id, name,
    colour, material[, spool states])."""
    filaments, spools = [], []
    for row in rows:
        fid, name, colour, material = row[:4]
        states = row[4] if len(row) > 4 else ("Unopened",)
        record = _filament(fid, name, colour=colour, material=material)
        filaments.append(record)
        for state in states:
            spools.append(
                _spool(
                    100 * fid + len(spools), record, state="" if state == "Empty" else state, archived=state == "Empty"
                )
            )
    return _inventory(filaments, spools)


def _build(colours, inventory, asked=None, *, same=2.0, close=10.0, materials=MATERIALS):
    return colour_matches.build(colours, inventory, same=same, close=close, materials=materials, asked=asked)


def _offered(match):
    return [(offer.filament.name, round(offer.difference, 2)) for offer in match.offered]


def test_every_filament_of_the_same_colour_is_offered_and_the_first_is_picked():
    """Every filament of the same colour, with its spools."""
    inventory = _stock((1, "Red", "D0001A", "PLA"), (2, "Exact red", "D6001C", "PLA"), (3, "Orange", "E3242B", "PLA"))

    match = _build([_colour(1, RED)], inventory).matches[0]

    assert match.kind == SAME
    assert _offered(match) == [("Bambu Lab Exact red", 0.0), ("Bambu Lab Red", 1.26)]
    assert match.pick.filament.name == "Bambu Lab Exact red" and match.reasons == []
    assert match.offered[0].filament.spools == "1 spool: Unopened 1,000 g."


def test_else_up_to_three_close_ones_nearest_first():
    inventory = _stock(
        (1, "Firebrick", "B22222", "PLA"),
        (2, "Crimson", "C8102E", "PLA"),
        (3, "Dark red", "C00018", "PLA"),
        (4, "Rose", "E3242B", "PLA"),
        (5, "Pure red", "FF0000", "PLA"),
    )

    match = _build([_colour(1, RED)], inventory).matches[0]

    assert match.kind == CLOSE
    assert _offered(match) == [("Bambu Lab Rose", 4.44), ("Bambu Lab Dark red", 4.54), ("Bambu Lab Crimson", 5.41)]
    # The rest follow in the pick box, nearest first: Pure red is past 10.
    assert [o.filament.name for o in match.options[3:]] == ["Bambu Lab Firebrick", "Bambu Lab Pure red"]


def test_else_nothing_which_the_pop_up_writes_na():
    match = _build([_colour(1, RED)], _stock((1, "Blue", "0000FF", "PLA"))).matches[0]

    assert (match.kind, match.offered, match.pick) == (NONE, [], None)
    assert [o.filament.name for o in match.options] == ["Bambu Lab Blue"]


def test_the_limits_are_the_settings():
    inventory = _stock((1, "Red", "D0001A", "PLA"), (2, "Rose", "E3242B", "PLA"))

    assert _build([_colour(1, RED)], inventory, same=0.5, close=5.0).matches[0].kind == CLOSE
    assert _offered(_build([_colour(1, RED)], inventory, same=0.5, close=1.0).matches[0]) == []
    assert _offered(_build([_colour(1, RED)], inventory, same=5.0).matches[0]) == [
        ("Bambu Lab Red", 1.26),
        ("Bambu Lab Rose", 4.44),
    ]


def test_only_a_spool_that_is_not_empty_counts_and_a_filament_with_none_is_never_shown():
    """Ordered, Unopened and Opened count, and one with no State, which
    is not archived; an Empty one is pickable with its warning; one with
    no spool at all is never shown."""
    inventory = _stock(
        (1, "Ordered red", "D6001C", "PLA", ("Ordered",)),
        (2, "Stateless red", "D6001C", "PLA", ("",)),
        (3, "Used up red", "D6001C", "PLA", ("Empty", "Empty")),
    )
    inventory = dataclasses.replace(
        inventory, filaments=inventory.filaments + (_filament(4, "Never bought red", colour="D6001C"),)
    )

    match = _build([_colour(1, RED)], inventory, {"pick_1": "3"}).matches[0]

    assert [o.filament.name for o in match.offered] == ["Bambu Lab Ordered red", "Bambu Lab Stateless red"]
    assert [o.filament.name for o in match.options] == [
        "Bambu Lab Ordered red",
        "Bambu Lab Stateless red",
        "Bambu Lab Used up red",
    ]
    assert match.pick.filament.spools == "Only empty spools."
    assert match.reasons == ["Its spools are all empty."]


def test_a_filament_of_several_colours_never_matches_one_colour():
    inventory = _stock((1, "Dual red", "D6001C", "PLA"))
    record = dict(inventory.filaments[0], multi_color_hexes="D6001C,000000")
    inventory = _inventory([record], [_spool(1, record)])

    match = _build([_colour(1, RED)], inventory, {"pick_1": "1"}).matches[0]

    assert match.kind == NONE
    assert match.pick.difference is None
    assert match.reasons == ["A filament of several colors."]


def test_a_colour_of_several_colours_is_split_with_nothing_recommended():
    inventory = _stock((1, "Red", "D6001C", "PLA"))

    match = _build([_colour(1, RED, others="#000000")], inventory, {"pick_1": "1"}).matches[0]

    assert (match.kind, match.offered, match.codes) == (SPLIT, [], (RED, "#000000"))
    assert match.reasons == ["The file's filament is of several colors, so nothing is recommended for it."]
    assert _build([_colour(1, RED, others="#000000")], inventory).matches[0].pick is None


def test_colours_printed_together_are_matched_in_one_material_the_file_s_to_start():
    """The cats, one object painted in two colours."""
    inventory = _stock(
        (1, "Black PETG", "000000", "PETG"),
        (2, "Red PETG", "D6001C", "PETG"),
        (3, "Black PLA", "000000", "PLA"),
        (4, "Red Silk", "D6001C", "Silk"),
        (5, "Black ABS", "000000", "ABS"),
    )
    colours = [_colour(1, "#000000", material="PETG", together=1), _colour(2, RED, material="PETG", together=1)]

    found = _build(colours, inventory)

    group = found.groups[0]
    assert (group.number, group.slots, group.material, group.named) == (1, [1, 2], "petg", "PETG")
    assert [choice.label for choice in group.choices] == ["ABS", "PETG, PET", "PLA, PLA+, Silk"]
    assert [_offered(match) for match in found.matches] == [
        [("Bambu Lab Black PETG", 0.0)],
        [("Bambu Lab Red PETG", 0.0)],
    ]
    assert not found.apart

    # Another material: the picks are made again in it, Silk counting as PLA.
    found = _build(colours, inventory, {"material_1": "pla", "was_1": "petg", "pick_1": "1", "pick_2": "2"})

    assert [match.pick.filament.name for match in found.matches] == ["Bambu Lab Black PLA", "Bambu Lab Red Silk"]

    # A pick in a material that may not bond well says so.
    found = _build(colours, inventory, {"material_1": "pla", "was_1": "pla", "pick_1": "5", "pick_2": "4"})

    assert found.matches[0].reasons == ["ABS may not bond well with the PLA it is printed together with."]
    assert found.matches[1].reasons == []


def test_colours_printed_apart_are_matched_in_any_material_the_file_s_first():
    """Ozzy, objects of one colour each."""
    inventory = _stock(
        (1, "Black ABS", "000000", "ABS"), (2, "Black PLA+", "000000", "PLA+"), (3, "Red", "D6001C", "PETG")
    )

    found = _build([_colour(1, "#000000", material="PLA"), _colour(2, RED, material="PLA")], inventory)

    assert found.apart and not found.groups
    assert _offered(found.matches[0]) == [("Bambu Lab Black PLA+", 0.0), ("Bambu Lab Black ABS", 0.0)]
    assert _offered(found.matches[1]) == [("Bambu Lab Red", 0.0)]


def test_a_pick_that_is_not_recommended_says_why():
    """Any filament may be picked; one that is not recommended carries the
    triangle and its reasons."""
    inventory = _stock(
        (1, "Red", "D6001C", "PLA"),
        (2, "Rose", "E3242B", "PLA"),
        (3, "Blue", "0000FF", "PLA", ("Empty",)),
    )
    colours = [_colour(1, RED)]

    assert _build(colours, inventory, {"pick_1": "2"}).matches[0].reasons == ["Not recommended: a difference of 4.4."]
    assert _build(colours, inventory, {"pick_1": "3"}).matches[0].reasons == [
        "Not close: a difference of 46.5.",
        "Its spools are all empty.",
    ]
    assert _build(colours, inventory, {"pick_1": ""}).matches[0].pick is None
    assert _build(colours, inventory, {"pick_1": "99"}).matches[0].pick is None
    options = _build(colours, inventory).matches[0].options
    assert [(o.filament.name, o.recommended) for o in options] == [
        ("Bambu Lab Red", True),
        ("Bambu Lab Rose", False),
        ("Bambu Lab Blue", False),
    ]


def test_the_plate_box_shows_one_plate_s_colours_and_keeps_the_others_picks():
    inventory = _stock((1, "Red", "D6001C", "PLA"), (2, "Black", "000000", "PLA"), (3, "White", "FFFFFF", "PLA"))
    colours = [
        _colour(1, RED, plates="1,2"),
        _colour(2, "#000000", plates="2", together=1),
        _colour(3, "#FFFFFF", plates="3", together=1),
    ]

    found = _build(colours, inventory, {"plate": "3", "pick_1": "2"})

    assert found.plates == [1, 2, 3] and found.plate == 3
    assert [match.slot for match in found.matches] == [3]
    assert [group.slots for group in found.groups] == [[3]] and not found.apart
    assert found.every[0].pick.filament.name == "Bambu Lab Black"
    assert _build(colours, inventory, {"plate": "9"}).plate is None
    assert _build([_colour(1, RED, plates="1")], inventory).plates == []


def test_without_a_spoolman_read_the_colours_alone():
    found = _build([_colour(1, RED), _colour(2, "#000000")], None)

    assert not found.matched
    assert [(match.kind, match.options, match.pick) for match in found.matches] == [(NONE, [], None)] * 2


# --- the pop-up and the model's page ---------------------------------------------------


@pytest.fixture
def shelf(tmp_path, fake_spoolman):
    """A pack with the cats, two colours painted together, and Ozzy, three
    printed apart on three plates, beside a Spoolman with a spool of each."""
    config = _config(tmp_path, "stl_lib")
    pack = tmp_path / "stl_lib" / "Animals" / "Cats"
    pack.mkdir(parents=True)
    _bambu(pack / "Cats.3mf", ["#000000", RED])
    _bambu(pack / "Ozzy.3mf", ["#000000", RED])
    _bambu(pack / "Plain.3mf", ["#000000", RED])
    reconcile_library(config, folder_id=None)
    conn = _conn(config)
    conn.row_factory = sqlite3.Row
    ids = {row["relative_path"]: (row["id"], row["size_bytes"]) for row in conn.execute("SELECT * FROM models")}
    readings = {
        "Cats.3mf": (
            ProjectColour(1, "#000000", material="PETG", filament="Bambu PETG Basic", plates=(1,), together=1),
            ProjectColour(2, RED, material="PETG", filament="Bambu PETG Basic", plates=(1,), together=1),
        ),
        "Ozzy.3mf": (
            ProjectColour(1, "#F5547C", material="PLA", plates=(6,)),
            ProjectColour(2, "#000000", material="PLA", plates=(2, 3)),
            ProjectColour(5, RED, material="PLA", plates=(8,)),
        ),
    }
    with conn:
        for name, colours in readings.items():
            library_db.record_project_colours(conn, ids[name][0], ids[name][1], ProjectReading(COLOURS, colours))
    server = fake_spoolman()
    black = _filament(1, "Basic Black", colour="000000", material="PETG")
    red = _filament(2, "Basic Red", colour="D6001C", material="PETG")
    silk = _filament(3, "Silk+ Candy Red", colour="C12E1F", material="PLA")
    server.filaments = [black, red, silk]
    server.spools = [_spool(10, black, state="Opened", used=970.0), _spool(11, red), _spool(12, silk)]
    pack_id = conn.execute("SELECT id FROM packs").fetchone()[0]
    yield dataclasses.replace(config, spoolman_url=server.url), conn, {k: v[0] for k, v in ids.items()}, pack_id, server
    conn.close()


@pytest.fixture
def client(shelf):
    from tests.unit.test_corrupted_marks import _client

    config, conn, ids, pack_id, server = shelf
    client = _client(config, conn)
    client.app.state.spoolman_watch.stop()
    yield client, conn, ids, pack_id, server
    client.__exit__(None, None, None)


def _popup(client, pack_id, model_id, **asked):
    answer = client.get(f"/packs/{pack_id}/models/{model_id}/colours", params=asked, headers={"HX-Request": "true"})
    assert answer.status_code == 200
    return answer.text


def _words(page: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page)).split())


def _reads(server) -> int:
    return sum(1 for method, path, _, _ in server.requests if method == "GET" and path == "/api/v1/filament")


def test_the_colour_column_opens_the_pop_up(client):
    test_client, _conn, ids, pack_id, _server = client

    page = test_client.get(f"/packs/{pack_id}").text

    cell = page[page.index(f'id="model-{ids["Cats.3mf"]}"') :]
    cell = cell[cell.index('class="colour-cell"') : cell.index('class="view-cell"')]
    assert f'href="/packs/{pack_id}/models/{ids["Cats.3mf"]}/colours" data-fetch-modal="Colors"' in cell


def test_the_pop_up_shows_the_matches_and_the_pick_boxes(client):
    test_client, _conn, ids, pack_id, server = client

    popup = _popup(test_client, pack_id, ids["Cats.3mf"])

    assert "<span hidden data-modal-title>Colors of Cats.3mf</span>" in popup
    words = _words(popup)
    assert "These colors meet on one object, so they are printed together and stay in one material." in words
    assert re.search(r'<option value="petg" selected>PETG, PET</option>', popup)
    assert "Bambu Lab Basic Black PETG · 0.0 · 1 spool: Opened 30 g." in words
    assert "Plate" not in words.split("Color In the file")[0]
    picks = re.findall(
        r'<select name="pick_(\d)" id="colour-matches-pick-\d" class="colour-pick" data-colour-pick', popup
    )
    assert picks == ["1", "2"]
    first = popup[popup.index('name="pick_1"') : popup.index("</select>", popup.index('name="pick_1"'))]
    assert re.search(r'<optgroup label="Recommended"><option value="1" selected\s+data-colours="000000:1.0"', first)
    assert '<optgroup label="Other filaments">' in first and "⚠ Bambu Lab Basic Red" in first
    assert '<input type="hidden" name="read" value="' in popup
    assert _reads(server) == 1


def test_the_boxes_draw_the_pop_up_again_from_the_same_read(client):
    """Picks live in the pop-up. A pick not recommended carries the
    triangle and its reasons; Spoolman is not asked again."""
    test_client, _conn, ids, pack_id, server = client
    read = re.search(r'name="read" value="([^"]+)"', _popup(test_client, pack_id, ids["Ozzy.3mf"])).group(1)

    popup = _popup(test_client, pack_id, ids["Ozzy.3mf"], read=read, plate="8", pick_5="1")

    assert _reads(server) == 1
    assert re.search(r'<option value="8" selected>Plate 8</option>', popup)
    assert [int(slot) for slot in re.findall(r'name="pick_(\d)" id=', popup)] == [5]
    boxes = popup[popup.index('id="colour-matches-form"') : popup.index("</form>")]
    assert re.findall(r'<input type="hidden" name="pick_(\d)" value="(\d*)">', boxes) == [("1", ""), ("2", "1")]
    words = _words(popup)
    assert "Each color is printed apart, so each is matched in any material." in words
    assert "Not close: a difference of" in words
    assert 'aria-label="Why this pick is not recommended"' in popup


def test_a_click_without_javascript_goes_to_the_model_page_which_shows_the_same(client):
    test_client, _conn, ids, pack_id, _server = client
    model = ids["Ozzy.3mf"]

    answer = test_client.get(f"/packs/{pack_id}/models/{model}/colours?plate=6", follow_redirects=False)

    assert answer.status_code == 303
    assert answer.headers["location"] == f"/packs/{pack_id}/models/{model}/view?plate=6#colours"
    page = test_client.get(f"/packs/{pack_id}/models/{model}/view", params={"plate": "6"}).text
    section = page[page.index('<section class="model-colours" id="colours"') :]
    assert '<option value="6" selected>Plate 6</option>' in section and "N/A" in _words(section)
    assert '<noscript><button type="submit">Show</button></noscript>' in section
    assert (
        test_client.get(f"/packs/{pack_id + 1}/models/{model}/colours", headers={"HX-Request": "true"}).status_code
        == 404
    )


def test_without_a_spoolman_the_colours_alone_and_who_connects_one(shelf):
    from tests.unit.test_activity import _viewer
    from tests.unit.test_corrupted_marks import _client

    config, conn, ids, pack_id, _server = shelf
    test_client = _client(dataclasses.replace(config, spoolman_url=""), conn)
    try:
        popup = _popup(test_client, pack_id, ids["Cats.3mf"])
        assert "No Spoolman is connected, so nothing is matched with these colors." in _words(popup)
        assert 'href="/admin/settings#setting-spoolman"' in popup
        assert "data-colour-pick" not in popup and "In your Filament Manager" not in popup
        _viewer(test_client, config)
        popup = _popup(test_client, pack_id, ids["Cats.3mf"])
        assert "An admin connects one." in _words(popup) and "/admin/settings" not in popup
    finally:
        test_client.__exit__(None, None, None)


def test_while_spoolman_does_not_answer_the_copy_and_when_it_was_read(client):
    """The last copy, saying when it last answered; after a restart with
    no copy, the colours alone."""
    test_client, _conn, ids, pack_id, server = client
    _popup(test_client, pack_id, ids["Cats.3mf"])
    _down(test_client.app, server)

    popup = _popup(test_client, pack_id, ids["Cats.3mf"])

    words = _words(popup)
    assert re.search(r"Spoolman stopped answering at \S+ \. The matches are from what it held at \S+ \.", words)
    assert "Bambu Lab Basic Black" in words

    test_client.app.state.spoolman_watch._kept = None
    words = _words(_popup(test_client, pack_id, ids["Cats.3mf"]))
    assert "The tool has not read it since it started, so nothing is matched with these colors." in words
    assert "In your Filament Manager" not in words


# --- Admin -> Settings ------------------------------------------------------------------


def _setting(test_client, slug, value):
    page = test_client.get("/admin/settings").text
    csrf = page.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]
    return test_client.post(
        f"/admin/settings/{slug}", data={"value": value, "csrf_token": csrf}, headers={"HX-Request": "true"}
    ).text


def test_the_three_rows_save_themselves_and_the_pop_up_follows_them(client):
    test_client, conn, ids, pack_id, _server = client
    page = _words(test_client.get("/admin/settings").text)
    assert "Color matches" in page
    # Both tolerances on one line, with one (i).
    assert re.search(r"Color tolerance: Same (Save )?\| Close (Save )?i Same: how much", page)
    assert "Interchangeable materials:" in page
    # What the numbers are, behind the heading's (i).
    assert "The tolerances are Delta E values (CIEDE2000)" in page and "2 to 10: visible at a glance." in page

    # A box answers with itself alone: the one beside it may be typed in.
    row = _setting(test_client, "colour-close", "5")
    assert 'value="5"' in row and 'id="setting-colour-close"' in row
    assert "setting-colour-same" not in row and "Color tolerance:" not in row
    assert "Type a number from 0 to 100, such as 2 or 2.5." in _words(_setting(test_client, "colour-same", "200"))
    # Close is above Same, whichever is changed.
    for typed in ("2", "1"):
        assert "Close must be higher than Same (2)." in _words(_setting(test_client, "colour-close", typed))
    for typed in ("5", "6"):
        assert "Same must be lower than Close (5)." in _words(_setting(test_client, "colour-same", typed))
    assert settings.saved_or_default(conn, settings.COLOUR_CLOSE) == 5.0
    assert settings.saved_or_default(conn, settings.COLOUR_SAME) == 2.0
    row = _setting(test_client, "materials-alike", "PETG, PET, PLA")
    assert "PETG, PET, PLA</textarea>" in row and "setting-effect" not in row
    assert "is on two lines" in _words(_setting(test_client, "materials-alike", "PLA\nPLA, PETG"))

    popup = _popup(test_client, pack_id, ids["Cats.3mf"], material_1="petg", was_1="petg", pick_1="", pick_2="3")
    # Silk+ Candy Red, a PLA, now bonds with PETG.
    assert "may not bond" not in _words(popup)
    assert settings.saved_or_default(conn, settings.MATERIALS_ALIKE) == (("PETG", "PET", "PLA"),)


# --- colour templates ---------------------------------------------------------


def _templates(conn, model_id):
    return library_db.colour_templates(conn, model_id)


def _state(popup: str, form: str) -> dict[str, str]:
    """A template form's fields as the pop-up drew them."""
    part = popup[popup.index(f'class="{form}"') :]
    part = part[: part.index("</form>")]
    return dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', part))


def _post(test_client, url, fields, *, hx=True):
    page = test_client.get("/").text
    csrf = page.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]
    return test_client.post(
        url,
        data={**fields, "csrf_token": csrf},
        headers={"HX-Request": "true"} if hx else {},
        follow_redirects=False,
    )


def _save(test_client, pack_id, model_id, popup, name=""):
    fields = _state(popup, "colour-template-save")
    fields.pop("csrf_token", None)
    return _post(test_client, f"/packs/{pack_id}/models/{model_id}/colour-templates", {**fields, "name": name})


def test_a_template_keeps_its_picks_with_a_copy_of_each_filament(client):
    """Save as template keeps the picks shown, each with its filament's
    colour, brand, name and material."""
    test_client, conn, ids, pack_id, _server = client
    model = ids["Cats.3mf"]
    popup = _popup(test_client, pack_id, model, pick_2="3")

    answer = _save(test_client, pack_id, model, popup, name="Ghost cat")

    assert answer.status_code == 200
    ((template, picks),) = _templates(conn, model)
    assert template["name"] == "Ghost cat" and template["printed_at"] is None
    assert [(p.slot, p.file_code, p.filament_id, p.colours, p.brand, p.name, p.material) for p in picks] == [
        (1, "#000000", 1, "000000:1", "Bambu Lab", "Basic Black", "PETG"),
        (2, RED, 3, "C12E1F:1", "Bambu Lab", "Silk+ Candy Red", "PLA"),
    ]
    words = _words(answer.text)
    assert "Ghost cat" in words and "Use" in words and "Delete…" in words


def test_a_template_with_no_name_is_its_picks_names_and_one_with_no_pick_is_refused(client):
    test_client, conn, ids, pack_id, _server = client
    model = ids["Cats.3mf"]

    _save(test_client, pack_id, model, _popup(test_client, pack_id, model))
    refused = _save(test_client, pack_id, model, _popup(test_client, pack_id, model, pick_1="", pick_2=""))

    assert "Basic Black + Basic Red" in _words(refused.text)
    assert "Pick a filament for a color first." in _words(refused.text)
    assert len(_templates(conn, model)) == 1


def test_use_sets_the_boxes_as_the_template_has_them_and_as_designed_as_the_file_has(client):
    test_client, conn, ids, pack_id, _server = client
    model = ids["Cats.3mf"]
    library_db.add_colour_template(
        conn,
        model,
        "Silk",
        [
            library_db.TemplatePick(1, "#000000", 1, "000000:1", "Bambu Lab", "Basic Black", "PETG"),
            library_db.TemplatePick(2, RED, 3, "C12E1F:1", "Bambu Lab", "Silk+ Candy Red", "PLA"),
        ],
        user_id=None,
    )
    template_id = _templates(conn, model)[0][0]["id"]

    used = _popup(test_client, pack_id, model, use=str(template_id))

    assert re.search(r'<option value="3" selected', used[used.index('name="pick_2"') :])
    # The group takes its first pick's material: PETG, and the PLA warned.
    assert re.search(r'<option value="petg" selected>', used)
    assert "PLA may not bond well with the PETG it is printed together with." in _words(used)
    designed = _popup(test_client, pack_id, model, pick_2="3", use="file")
    assert re.search(r'<option value="2" selected', designed[designed.index('name="pick_2"') :])

    # A template that starts in another material than the file's: the
    # group takes the template's, PLA, and the PETG red is the one warned.
    library_db.add_colour_template(
        conn,
        model,
        "Silk first",
        [
            library_db.TemplatePick(1, "#000000", 3, "C12E1F:1", "Bambu Lab", "Silk+ Candy Red", "PLA"),
            library_db.TemplatePick(2, RED, 2, "D6001C:1", "Bambu Lab", "Basic Red", "PETG"),
        ],
        user_id=None,
    )
    used = _popup(test_client, pack_id, model, use=str(_templates(conn, model)[1][0]["id"]))
    assert re.search(r'<option value="pla" selected>', used)
    assert "PETG may not bond well with the PLA it is printed together with." in _words(used)


def test_printed_on_a_template_marks_the_file_and_unticked_leaves_it(client):
    """Any account ticks it."""
    from tests.unit.test_activity import _viewer

    test_client, conn, ids, pack_id, _server = client
    model = ids["Cats.3mf"]
    _save(test_client, pack_id, model, _popup(test_client, pack_id, model))
    template_id = _templates(conn, model)[0][0]["id"]
    _viewer(test_client, _config_of(test_client))
    url = f"/packs/{pack_id}/models/{model}/colour-templates/{template_id}/printed"

    ticked = _post(test_client, url, {"printed": "on"})

    assert re.search(r'<input type="checkbox" name="printed" value="on" checked> Printed</label> <time', ticked.text)
    assert _templates(conn, model)[0][0]["printed_at"]
    assert library_db.get_model(conn, model)["printed_status"] == "successful"
    _post(test_client, url, {"printed": "off"})
    assert _templates(conn, model)[0][0]["printed_at"] is None
    assert library_db.get_model(conn, model)["printed_status"] == "successful"


def _config_of(test_client):
    return test_client.app.state.config


def test_delete_asks_in_its_row_and_only_its_maker_or_an_admin_may(client):
    """What goes is shown before a delete."""
    from tests.unit.test_activity import _viewer

    test_client, conn, ids, pack_id, _server = client
    model = ids["Cats.3mf"]
    _save(test_client, pack_id, model, _popup(test_client, pack_id, model), name="Mine")
    template_id = _templates(conn, model)[0][0]["id"]

    asking = _popup(test_client, pack_id, model, ask=str(template_id))

    assert "Delete this template?" in _words(asking)
    url = f"/packs/{pack_id}/models/{model}/colour-templates/{template_id}/delete"
    _viewer(test_client, _config_of(test_client))
    assert "Delete…" not in _words(_popup(test_client, pack_id, model))
    assert _post(test_client, url, {}).status_code == 403
    assert len(_templates(conn, model)) == 1


def test_a_template_button_without_javascript_lands_on_the_model_page_as_it_was(client):
    test_client, conn, ids, pack_id, _server = client
    model = ids["Ozzy.3mf"]
    popup = _popup(test_client, pack_id, model, plate="8")
    fields = _state(popup, "colour-template-save")

    answer = _post(test_client, f"/packs/{pack_id}/models/{model}/colour-templates", fields, hx=False)

    assert answer.status_code == 303
    assert answer.headers["location"].startswith(f"/packs/{pack_id}/models/{model}/view?read=")
    assert "plate=8" in answer.headers["location"] and answer.headers["location"].endswith("#colours")
    template_id = _templates(conn, model)[0][0]["id"]
    url = f"/packs/{pack_id}/models/{model}/colour-templates/{template_id}/delete"
    assert _post(test_client, url, fields, hx=False).status_code == 303
    assert _templates(conn, model) == []


def test_a_template_warns_of_what_today_would_not_recommend(client):
    """The triangle and its reasons; a filament deleted in Spoolman
    still shows, marked so; a file read again with other colours keeps
    its templates, marked."""
    test_client, conn, ids, pack_id, server = client
    model = ids["Cats.3mf"]
    library_db.add_colour_template(
        conn,
        model,
        "",
        [
            library_db.TemplatePick(1, "#000000", 1, "000000:1", "Bambu Lab", "Basic Black", "PETG"),
            library_db.TemplatePick(2, RED, 9, "FF6A13:1", "Bambu Lab", "Basic Orange", "PETG"),
        ],
        user_id=None,
    )

    popup = _popup(test_client, pack_id, model)
    words = _words(popup)

    assert 'is-gone" title="Deleted in Spoolman"' in popup
    assert "Basic Black + Basic Orange" in words
    assert "Bambu Lab Basic Orange: Deleted in Spoolman. Not close: a difference of" in words
    assert "Made for an earlier version of this file" not in words

    with conn:
        conn.execute("UPDATE model_colours SET code = '#FFFFFF' WHERE model_id = ? AND slot = 2", (model,))
    words = _words(_popup(test_client, pack_id, model))
    assert "Made for an earlier version of this file" in words


def test_without_a_spoolman_templates_show_from_their_copies(shelf):
    from tests.unit.test_corrupted_marks import _client

    config, conn, ids, pack_id, _server = shelf
    model = ids["Cats.3mf"]
    library_db.add_colour_template(
        conn,
        model,
        "Kept",
        [library_db.TemplatePick(1, "#000000", 9, "123456:1", "Brand", "Gone", "PLA"), library_db.TemplatePick(2, RED)],
        user_id=None,
    )
    test_client = _client(dataclasses.replace(config, spoolman_url=""), conn)
    try:
        popup = _popup(test_client, pack_id, model)
    finally:
        test_client.__exit__(None, None, None)

    words = _words(popup)
    assert "Kept" in words and "Deleted in Spoolman" not in popup and "Save as template" not in words
    assert '<i style="background:#123456;opacity:1.0">' in popup
    assert 'title="No pick"' in popup


def test_deleting_a_file_or_a_pack_says_how_many_colour_templates_go(client):
    test_client, conn, ids, pack_id, _server = client
    for _ in range(2):
        _save(test_client, pack_id, ids["Cats.3mf"], _popup(test_client, pack_id, ids["Cats.3mf"]))

    files = test_client.get(
        f"/packs/{pack_id}/delete-models", params={"ids": ids["Cats.3mf"]}, headers={"HX-Request": "true"}
    ).text
    pack = test_client.get(f"/packs/{pack_id}/delete/confirm", headers={"HX-Request": "true"}).text
    plain = test_client.get(
        f"/packs/{pack_id}/delete-models", params={"ids": ids["Plain.3mf"]}, headers={"HX-Request": "true"}
    ).text

    assert "Set on them 2 color templates" in _words(files)
    assert "2 color templates" in _words(pack)
    assert "color template" not in _words(plain)


def test_a_template_follows_its_file_to_a_twin_or_keeps_the_copy(client):
    """As a mark does. A copy deleted gives its templates to the model
    holding the same bytes; with none, the copy is kept."""
    from omnichest3d.library_db import handover

    _test_client, conn, ids, pack_id, _server = client
    model = ids["Cats.3mf"]
    library_db.add_colour_template(conn, model, "Mine", [library_db.TemplatePick(1, "#000000", 1)], user_id=None)
    pack_dir = conn.execute("SELECT stl_out_path FROM packs WHERE id = ?", (pack_id,)).fetchone()[0]

    assert "a color template" in handover.did_to_model(conn, model)

    # The folder Copy holds Cats.3mf again, which the pack's top holds:
    # the top's Cats.3mf is the twin of the copy's.
    def indexed(path, sha256):
        conn.execute(
            "INSERT OR REPLACE INTO pack_files (pack_id, relative_path, size_bytes, mtime_ns, crc32, sha256) "
            "VALUES (?, ?, 1, 1, 1, ?)",
            (pack_id, path, sha256),
        )

    with conn:
        conn.execute("UPDATE models SET relative_path = 'Copy/Cats.3mf' WHERE id = ?", (model,))
        twin = conn.execute(
            "INSERT INTO models (pack_id, relative_path, ext, size_bytes) VALUES (?, 'Cats.3mf', '3mf', 1)",
            (pack_id,),
        ).lastrowid
        indexed("Copy/Cats.3mf", b"\x01")
        indexed("Cats.3mf", b"\x01")
    handed = handover.to_twins(conn, pack_id, pack_dir, "Copy", pack_id, pack_dir)
    assert handed.templates == ((_templates(conn, model)[0][0]["id"], twin),) and not handed.keeps
    handover.give(conn, handed, pack_id)
    assert len(_templates(conn, twin)) == 1 and _templates(conn, model) == []

    library_db.add_colour_template(conn, model, "Again", [library_db.TemplatePick(1, "#000000", 1)], user_id=None)
    with conn:
        indexed("Cats.3mf", b"\x02")
    handed = handover.to_twins(conn, pack_id, pack_dir, "Copy", pack_id, pack_dir)
    assert "no other model holding the same file can take its color template" in handed.kept


# --- the 3D view's Colors box ---


def _drawn(test_client, pack_id, model_id):
    answer = test_client.get(f"/packs/{pack_id}/models/{model_id}/colour-templates")
    assert answer.status_code == 200 and answer.headers["cache-control"] == "no-store"
    return answer.json()["templates"]


def test_the_3d_view_is_given_each_template_s_colours_by_filament(client):
    """The picked filament's color and name for each of the file's
    filaments, and none where there is no pick; to a viewer too, and
    without a read of Spoolman."""
    from tests.unit.test_activity import _viewer

    test_client, conn, ids, pack_id, server = client
    model = ids["Cats.3mf"]
    assert _drawn(test_client, pack_id, model) == []
    _save(test_client, pack_id, model, _popup(test_client, pack_id, model, pick_1="1", pick_2="3"), name="Candy cat")
    _save(test_client, pack_id, model, _popup(test_client, pack_id, model, pick_1="", pick_2="2"))
    first, second = (template["id"] for template, _picks in _templates(conn, model))
    reads = _reads(server)
    _viewer(test_client, _config_of(test_client))

    drawn = _drawn(test_client, pack_id, model)

    assert [(template["id"], template["label"]) for template in drawn] == [(first, "Candy cat"), (second, "Basic Red")]
    candy, partial = (template["colours"] for template in drawn)
    assert [(colour["filament"], colour["code"]) for colour in candy] == [(1, "#000000"), (2, "#C12E1F")]
    assert candy[1]["name"].endswith("Silk+ Candy Red")
    assert partial[0] == {"filament": 1, "code": "", "name": "No pick", "opacity": 1.0}
    assert partial[1]["code"] == "#D6001C"
    assert _reads(server) == reads


def test_the_3d_view_s_templates_are_their_copies_without_a_spoolman(shelf):
    """A filament Spoolman no longer tells of keeps its color, and one of
    several colors gives its first."""
    from tests.unit.test_corrupted_marks import _client

    config, conn, ids, pack_id, _server = shelf
    model = ids["Cats.3mf"]
    library_db.add_colour_template(
        conn,
        model,
        "",
        [
            library_db.TemplatePick(1, "#000000", 9, "1F6FD6:1 FFFFFF:0.5", "Bambu Lab", "Silk Duo", "PLA"),
            library_db.TemplatePick(2, RED, None, "FF7A1A:1", "", "A print's orange", "PLA"),
        ],
        user_id=None,
    )
    with _client(dataclasses.replace(config, spoolman_url=""), conn) as test_client:
        (template,) = _drawn(test_client, pack_id, model)
        assert test_client.get(f"/packs/{pack_id + 1}/models/{model}/colour-templates").status_code == 404

    assert [colour["code"] for colour in template["colours"]] == ["#1F6FD6", "#FF7A1A"]
    assert [colour["name"] for colour in template["colours"]] == ["Bambu Lab Silk Duo", "A print's orange"]


# --- colors picked on the 3D view ---


def _save_view(test_client, pack_id, model_id, **fields):
    return _post(test_client, f"/packs/{pack_id}/models/{model_id}/colour-templates/view", fields, hx=False)


def test_a_viewer_saves_the_colours_picked_on_the_3d_view(client):
    """Viewers pick and save too. A filament is kept with its copy, a wheel's
    color without one, and each shows so."""
    from tests.unit.test_activity import _viewer

    test_client, conn, ids, pack_id, server = client
    model = ids["Cats.3mf"]
    _popup(test_client, pack_id, model)
    reads = _reads(server)
    _viewer(test_client, _config_of(test_client))

    answer = _save_view(
        test_client, pack_id, model, name=" For Ana ", colour_1="#1f6fd6", filament_2="3", colour_2="#C12E1F"
    )

    assert answer.status_code == 200 and _reads(server) == reads
    ((template, picks),) = _templates(conn, model)
    assert (template["id"], template["name"]) == (answer.json()["id"], "For Ana")
    viewer = conn.execute("SELECT id FROM users WHERE role = 'viewer'").fetchone()[0]
    assert template["made_by"] == viewer
    assert picks[0] == library_db.TemplatePick(1, "#000000", None, "1F6FD6:1")
    assert (picks[1].filament_id, picks[1].colours, picks[1].name) == (3, "C12E1F:1", "Silk+ Candy Red")
    (drawn,) = answer.json()["templates"]
    assert [(colour["code"], colour["name"]) for colour in drawn["colours"]][0] == ("#1F6FD6", "No filament")

    # The pop-up: the color, that it has no filament, and its maker's Delete….
    popup = _popup(test_client, pack_id, model)
    row = popup[popup.index(f'id="colour-template-{template["id"]}"') :]
    assert 'title="No filament"' in row and "background:#1F6FD6" in row
    assert "#1F6FD6: No filament is picked." in row and "Not in your Filament Manager" not in row
    assert "Delete…" in _words(row)


def test_a_colour_with_no_filament_near_it_is_no_pick_unless_it_is_the_file_s(client):
    """Used in the pop-up, a color changed on the wheel has no pick when
    nothing in stock is close to it: what is near the file's color is not
    near the one picked. The file's own, saved beside it, keeps its
    recommendation and warns of nothing."""
    test_client, conn, ids, pack_id, _server = client
    model = ids["Cats.3mf"]
    _save_view(test_client, pack_id, model, colour_1="#000000", colour_2="#1F6FD6")
    ((template, _picks),) = _templates(conn, model)

    used = _popup(test_client, pack_id, model, use=str(template["id"]))

    state = _state(used, "colour-template-save")
    assert (state["pick_1"], state["pick_2"]) == ("1", "")
    assert "#000000 + #1F6FD6" in _words(used)
    assert "#1F6FD6: No filament is picked. No filament in stock is close." in used
    assert "#000000: No filament" not in used


def test_use_picks_the_nearest_filament_for_a_colour_saved_without_one(client):
    """Nearest to the color picked, not to the file's; the pop-up sends
    it on as a pick like any other, and the template says so."""
    test_client, conn, ids, pack_id, _server = client
    model = ids["Cats.3mf"]
    _save_view(test_client, pack_id, model, colour_1="#D40020", colour_2=RED)
    ((template, _picks),) = _templates(conn, model)

    used = _popup(test_client, pack_id, model, use=str(template["id"]))

    state = _state(used, "colour-template-save")
    assert (state["pick_1"], state["pick_2"]) == ("2", "2")
    assert not any(key.startswith("near_") for key in state)
    assert (
        "#D40020: No filament is picked. Use picks the nearest in stock, Bambu Lab Basic Red." in html.unescape(used)
    )


def test_the_nearest_follows_the_rules_of_a_recommendation():
    """In the material of the group it is printed with; in stock; within
    the limit for Close; and a pick asked for goes before it."""
    stock = _stock(
        (1, "Blue PLA", "2040E0", "PLA"),
        (2, "Blue PETG", "2244E4", "PETG"),
        (3, "Same blue, empty", "1F6FD6", "PETG", ("Empty",)),
        (4, "Black", "000000", "PETG"),
    )
    together = [_colour(1, "#000000", material="PETG", together=1), _colour(2, "#FFFFFF", material="PETG", together=1)]
    apart = [_colour(1, "#000000", material="PLA")]

    def picked(colours, **asked):
        pick = _build(colours, stock, asked).every[0].pick
        return pick and pick.filament.id

    assert picked(together, near_1="#2040E0") == 2
    assert picked(apart, near_1="#2040E0") == 1
    assert picked(apart, near_1="#1F6FD6") is None
    assert picked(apart, near_1="#2040E0", pick_1="4") == 4
    assert picked(apart, near_1="nonsense") == 4


def test_the_rest_of_a_template_is_saved_as_the_template_has_it(client):
    """A template changed on the view: the picks not touched are taken over
    whole, a print's own color and no pick among them."""
    test_client, conn, ids, pack_id, _server = client
    model = ids["Ozzy.3mf"]
    pick = library_db.TemplatePick
    base = library_db.add_colour_template(
        conn,
        model,
        "",
        [
            pick(1, "#F5547C", 9, "112233:0.5", "Shop", "Sold out", "PLA"),
            pick(2, "#000000", None, "445566:1", "", "Bambu PLA Basic", "PLA"),
            pick(5, RED),
        ],
        user_id=None,
    )
    kept = {f"kept_{slot}": str(base) for slot in (1, 2, 5)}

    _save_view(test_client, pack_id, model, **kept, colour_1="#112233", colour_2="#445566")
    _save_view(test_client, pack_id, model, kept_1=str(base + 999), colour_1="#112233", filament_2="77")

    _base, whole, gone = (picks for _template, picks in _templates(conn, model))
    assert whole == _base
    # A template, or a filament, that is gone since leaves the color alone.
    assert gone == [pick(1, "#F5547C", None, "112233:1"), pick(2, "#000000"), pick(5, RED)]


@pytest.mark.parametrize(
    "fields, said",
    [
        ({}, "Pick a color first."),
        ({"colour_1": "red"}, "red is no color code"),
        ({"colour_1": "#12345G"}, "is no color code"),
        ({"colour_9": "#123456"}, "Pick a color first."),
        ({"colour_1": "#123456", "opacity_1": "0.05"}, "0.05 is no opacity: a number from 0.1 to 1."),
        ({"colour_1": "#123456", "opacity_1": "nan"}, "nan is no opacity"),
        ({"colour_1": "#123456", "opacity_1": "half"}, "half is no opacity"),
    ],
)
def test_what_is_no_colour_is_refused(client, fields, said):
    test_client, conn, ids, pack_id, _server = client
    answer = _save_view(test_client, pack_id, ids["Cats.3mf"], **fields)
    assert answer.status_code == 400 and said in answer.json()["detail"]
    assert _templates(conn, ids["Cats.3mf"]) == []


def _near(test_client, **asked):
    answer = test_client.get("/filaments/near", params=asked)
    assert answer.status_code == 200
    return answer.json()


def test_the_colour_box_lists_the_nearest_filaments(client):
    """Nearest first, by the difference the pop-up tells; words narrow
    them; read once as the box opens, and then from the copy."""
    test_client, _conn, _ids, _pack_id, server = client
    reads = _reads(server)

    first = _near(test_client, code="#D01020")
    assert _reads(server) == reads + 1
    assert [filament["id"] for filament in first["filaments"]] == [2, 3, 1]
    assert first["said"] == "" and first["count"] == 3
    assert first["filaments"][0] == {
        "id": 2,
        "name": "Bambu Lab Basic Red",
        "material": "PETG",
        "codes": ["#D6001C"],
        "opacity": 1.0,
        "empty": False,
    }
    assert [f["id"] for f in _near(test_client, code="#000000", read="1")["filaments"]] == [1, 3, 2]
    assert [f["id"] for f in _near(test_client, code="#000000", read="1", q="red petg")["filaments"]] == [2]
    assert _near(test_client, code="#000000", read="1", q="blue") == {"said": "", "count": 0, "filaments": []}
    assert _reads(server) == reads + 1
    assert test_client.get("/filaments/near", params={"code": "red"}).status_code == 400


def test_the_colour_box_without_a_spoolman_s_answer(client):
    """Its copy, said to be one; and with no copy, only why."""
    test_client, _conn, _ids, _pack_id, server = client
    _near(test_client, code="#000000")
    _down(test_client.app, server)

    kept = _near(test_client, code="#000000")

    assert kept["said"] == "Spoolman answered with an error (HTTP 503). The filaments are from its last answer."
    assert kept["count"] == 3
    test_client.app.state.spoolman_watch._kept = None
    said = "Spoolman answered with an error (HTTP 503)."
    assert _near(test_client, code="#000000") == {"said": said, "count": 0, "filaments": []}


def test_the_colour_box_without_a_spoolman(shelf):
    from tests.unit.test_corrupted_marks import _client

    config, conn, _ids, _pack_id, _server = shelf
    with _client(dataclasses.replace(config, spoolman_url=""), conn) as test_client:
        assert _near(test_client, code="#000000")["said"].startswith("No Spoolman is connected")


def test_many_filaments_are_cut_to_the_nearest_and_counted():
    stock = _stock(*((n, f"Gray {n}", f"{n:02X}{n:02X}{n:02X}", "PLA") for n in range(1, 151)))
    found, count = colour_matches.nearest(stock, MATERIALS, "#000000", "")
    assert (len(found), count) == (colour_matches.NEAREST_LISTED, 150)
    assert found[0].name.endswith("Gray 1")


# --- translucent filament ---


@pytest.mark.parametrize(
    "said, words, drawn",
    [
        (None, ("Basic Red", "PLA"), 1.0),
        (0.5, ("Basic Red", "PLA"), 0.5),
        # Translucent by name, material or color family, and nothing set.
        (None, ("Translucent Purple",), 0.25),
        (None, ("Basic", "PETG transparent"), 0.25),
        (None, ("Water", "PLA", "Clear"), 0.25),
        (None, ("Nuclear Green", "Clearance PLA"), 1.0),
        # What is set goes before the name, solid too.
        (0.7, ("Clear",), 0.7),
        (1.0, ("Clear",), 1.0),
        # Never so little that nothing is seen.
        (0.0, ("Clear",), 0.1),
    ],
)
def test_how_opaque_the_3d_view_draws_a_filament(said, words, drawn):
    assert colour_matches.drawn_opacity(said, *words) == drawn


def test_a_spoolman_filament_is_drawn_as_it_says_or_by_its_name_and_family():
    stock = _stock(
        (1, "Basic Red", "D6001C", "PLA"),
        (2, "Translucent Blue", "2040E0", "PLA"),
        (3, "Translucent Blue", "2040E080", "PLA"),
        (4, "Clear", "F0F0F0FF", "PLA"),
        (5, "Water", "F0F0F0", "PLA"),
    )
    stock.filaments[4]["extra"] = {"omnichest_color_family": '"Clear"'}
    found = {f.id: f.opacity for f in colour_matches.filaments_of(stock, MATERIALS)}
    assert found == {1: 1.0, 2: 0.25, 3: 0.5, 4: 1.0, 5: 0.25}
    # The Filament Manager and the pop-up show what Spoolman says.
    assert [f.translucent for f in colour_matches.filaments_of(stock, MATERIALS)] == [False, False, True, False, False]


def test_an_opacity_set_on_the_3d_view_is_saved_with_the_template(client):
    """With a filament picked, beside a color without one, and on a
    template's pick taken over; none sent is the filament's own."""
    test_client, conn, ids, pack_id, _server = client
    model = ids["Cats.3mf"]
    _popup(test_client, pack_id, model)

    answer = _save_view(
        test_client, pack_id, model, colour_1="#1F6FD6", opacity_1="0.4", filament_2="3", opacity_2="0.55"
    )
    first = answer.json()
    assert [colour["opacity"] for colour in first["templates"][0]["colours"]] == [0.4, 0.55]
    _save_view(test_client, pack_id, model, kept_1=str(first["id"]), kept_2=str(first["id"]), opacity_1="1")
    _save_view(test_client, pack_id, model, colour_1="#1F6FD6", filament_2="3")

    saved, taken, plain = (picks for _template, picks in _templates(conn, model))
    assert [(pick.filament_id, pick.colours, pick.opacity) for pick in saved] == [
        (None, "1F6FD6:0.4", None), (3, "C12E1F:1", 0.55),
    ]
    assert [(pick.colours, pick.opacity) for pick in taken] == [("1F6FD6:1", None), ("C12E1F:1", 0.55)]
    assert [(pick.colours, pick.opacity) for pick in plain] == [("1F6FD6:1", None), ("C12E1F:1", None)]
    drawn = _drawn(test_client, pack_id, model)
    assert [[colour["opacity"] for colour in template["colours"]] for template in drawn] == [
        [0.4, 0.55], [1.0, 0.55], [1.0, 1.0],
    ]


def test_a_template_s_copy_of_a_translucent_filament_is_drawn_translucent(shelf):
    from tests.unit.test_corrupted_marks import _client

    config, conn, ids, pack_id, _server = shelf
    model = ids["Cats.3mf"]
    pick = library_db.TemplatePick
    picks = [
        pick(1, "#000000", 9, "1F6FD6:0.6", "Bambu Lab", "Gone", "PLA"),
        pick(2, RED, None, "FF7A1A:1", "", "Bambu PETG Translucent", "PETG"),
    ]
    library_db.add_colour_template(conn, model, "", picks, user_id=None)
    with _client(dataclasses.replace(config, spoolman_url=""), conn) as test_client:
        (template,) = _drawn(test_client, pack_id, model)
    assert [colour["opacity"] for colour in template["colours"]] == [0.6, 0.25]
