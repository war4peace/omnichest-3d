"""How a printer is shown (webui/printer_view.py): its state, its time
left and where it stands. The pages drawn from it are
test_webui_printers.py's."""

import pytest

from omnichest3d import library_db
from omnichest3d.moonraker import PrinterStatus
from omnichest3d.webui import printer_view
from omnichest3d.webui.printer_glance import Reading


def _printer(name="V-Core", **columns):
    return {
        "id": 1, "name": name, "status": library_db.IN_USE, "area": None, "rack": "1",
        "moonraker_url": "http://192.0.2.10", "monitoring_enabled": 1,
    } | columns


def _answered(klippy="ready", state="standby"):
    return Reading(PrinterStatus(klippy_state=klippy, state=state))


@pytest.mark.parametrize(
    "reading,key,words",
    [
        (None, "asking", "Asking…"),
        (Reading(unreachable=True), "off", "Off"),
        (Reading(error="/server/info answered HTTP 401"), "trouble", "Needs an API key"),
        (Reading(error="/server/info answered HTTP 502"), "trouble", "Answered wrongly"),
        (_answered("shutdown"), "trouble", "Klipper shut down"),
        (_answered("error"), "trouble", "Klipper error"),
        (_answered("disconnected"), "trouble", "Klipper not connected"),
        (_answered("startup"), "off", "Starting up"),
        (_answered(state="printing"), "printing", "Printing"),
        (_answered(state="paused"), "paused", "Paused"),
        (_answered(state="error"), "trouble", "Stopped with an error"),
        (_answered(state="standby"), "ready", "Ready"),
        (_answered(state="complete"), "ready", "Ready"),
        (_answered(state="cancelled"), "ready", "Ready"),
    ],
)
def test_the_state_of_a_printer(reading, key, words):
    """One state and one icon, wherever it is drawn."""
    assert printer_view.state_of(_printer(), reading) == printer_view.State(key, words)


def test_a_printer_that_is_not_asked_has_no_live_status():
    said = printer_view.State("none", "No live status")
    assert printer_view.state_of(_printer(moonraker_url=None), None) == said
    assert printer_view.state_of(_printer(monitoring_enabled=0), _answered()) == said
    retired = _printer(status=library_db.RETIRED)
    assert printer_view.state_of(retired, _answered()) == printer_view.State("none", "Retired")


@pytest.mark.parametrize(
    "seconds,words",
    [
        (0, "1m"), (89, "1m"), (24 * 60, "24m"), (3599, "1h 0m"), (9060, "2h 31m"),
        (86399, "1d 0h"), (97200, "1d 3h"), (259200, "3d 0h"),
    ],
)
def test_the_time_left_in_words(seconds, words):
    assert printer_view.left_words(seconds) == words


def test_names_are_in_the_order_a_person_reads_them():
    names = ["V10", "v2", "V1", "Rack 10", "Rack 2", "2", "10", "²"]
    assert sorted(names, key=printer_view.natural) == ["2", "10", "Rack 2", "Rack 10", "V1", "v2", "V10", "²"]


def test_where_a_printer_stands():
    assert printer_view.place(_printer(area="Hall A", rack="2")) == "Hall A, rack 2"
    assert printer_view.place(_printer(rack="2")) == "Rack 2"
    assert printer_view.place(_printer(area="Hall A", rack="Rack by the door")) == "Hall A, Rack by the door"
    assert printer_view.place(_printer(rack="rack B")) == "Rack B"


def test_the_picker_offers_those_in_use_by_place_and_the_one_already_chosen():
    here = _printer("B", id=1)
    there = _printer("A", id=2, area="Hall A")
    sold = _printer("Sold", id=3, status=library_db.RETIRED)

    def names(printers, chosen=None):
        return [(place, [p["name"] for p in group]) for place, group in printer_view.picker(printers, chosen)]

    assert names([here, sold]) == [("", ["B"])]
    assert names([here, there, sold]) == [("Hall A, rack 1", ["A"]), ("Rack 1", ["B"])]
    assert names([here, sold], chosen=3) == [("", ["B", "Sold"])]
    assert names([]) == []


@pytest.mark.parametrize(
    "sides,band",
    [
        ((180, 180, 180), "Under 200 mm"), ((100, 100, 199.9), "Under 200 mm"), ((200, None, None), "200 to 299 mm"),
        ((None, 299.5, 10), "200 to 299 mm"), ((300, 300, 300), "300 to 399 mm"), ((400, 10, 10), "400 mm and over"),
        ((None, None, None), ""), ((0, 0, 0), ""),
    ],
)
def test_a_size_goes_by_the_longest_side(sides, band):
    printer = dict(zip(("volume_x_mm", "volume_y_mm", "volume_z_mm"), sides, strict=True))
    assert printer_view.size_band(printer) == band
