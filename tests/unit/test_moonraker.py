"""Reading a printer's Moonraker, and only reading it (omnichest3d/moonraker.py).

Against a real HTTP server (the `fake_moonraker` fixture in
tests/conftest.py), because what matters here is what crosses the socket.
The first test is the reason the module has an allow-list at all: a plain
GET to /printer/emergency_stop shuts a real printer down, and leaves no line
in Moonraker's request log.
"""

import socket
import time
import urllib.request

import pytest

from omnichest3d import moonraker


def _closed_port_url() -> str:
    """An address nothing is listening on - what a printer that is off
    looks like, minus the wait for a timeout."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return f"http://127.0.0.1:{port}"


def _job(job_id="000000", start=1_700_000_000.0, **extra):
    return {"job_id": job_id, "filename": "x.gcode", "status": "completed", "start_time": start, **extra}


# --- the allow-list ---------------------------------------------------


def test_a_path_that_is_not_allow_listed_is_refused_before_anything_is_sent(fake_moonraker):
    printer = fake_moonraker()

    with pytest.raises(ValueError, match="not a path this module reads"):
        moonraker.get_json(printer.url, "/printer/emergency_stop", timeout=1)

    assert printer.requests == []


def test_everything_the_module_does_is_an_allow_listed_get(fake_moonraker):
    printer = fake_moonraker()
    printer.jobs = [_job()]

    moonraker.fetch_server_info(printer.url)
    moonraker.fetch_history(printer.url)

    assert set(printer.paths_requested) == {("GET", "/server/info"), ("GET", "/server/history/list")}
    assert {path for _, path in printer.paths_requested} <= moonraker.READ_ONLY_PATHS


# --- answers ----------------------------------------------------------


def test_the_result_is_unwrapped(fake_moonraker):
    printer = fake_moonraker()

    assert moonraker.fetch_server_info(printer.url)["components"] == printer.components


def test_the_api_key_is_sent_only_when_there_is_one(fake_moonraker):
    printer = fake_moonraker()

    moonraker.fetch_server_info(printer.url)
    # Blank, as a copy of the database leaves one out.
    moonraker.fetch_server_info(printer.url, api_key="      ")
    moonraker.fetch_server_info(printer.url, api_key="k3y")

    without, left_out, with_key = (headers for *_, headers in printer.requests)
    assert "X-Api-Key" not in without and "X-Api-Key" not in left_out
    assert with_key["X-Api-Key"] == "k3y"


def test_history_asks_for_everything_oldest_first(fake_moonraker):
    """`limit` defaults to 50 while `count` reports the full match - the
    silent trap. The client never relies on the default."""
    printer = fake_moonraker()
    printer.jobs = [_job(f"{n:06X}", start=1_700_000_000.0 + n) for n in range(60)]

    jobs = moonraker.fetch_history(printer.url)

    assert len(jobs) == 60
    assert [job["job_id"] for job in jobs][:2] == ["000000", "000001"]
    _, _, query, _ = printer.requests[0]
    assert query["limit"] == "0" and query["order"] == "asc"


def test_history_keeps_asking_when_a_page_comes_back_short_of_the_count(fake_moonraker):
    """A Moonraker that caps `limit=0` would otherwise be the 50-job trap
    again, one layer down: trusting that one page is all of it."""
    printer = fake_moonraker()
    printer.jobs = [_job(f"{n:06X}", start=1_700_000_000.0 + n) for n in range(5)]
    printer.page_cap = 2

    jobs = moonraker.fetch_history(printer.url)

    assert [job["job_id"] for job in jobs] == ["000000", "000001", "000002", "000003", "000004"]
    assert [query["start"] for _, _, query, _ in printer.requests] == ["0", "2", "4"]


def test_history_never_uses_before_or_since(fake_moonraker):
    """`before` 500s on any history holding a job with no end_time, and
    `since` is exclusive - see moonraker.fetch_history."""
    printer = fake_moonraker()
    printer.jobs = [_job()]

    moonraker.fetch_history(printer.url)

    _, _, query, _ = printer.requests[0]
    assert "before" not in query and "since" not in query


# --- the two ways it goes wrong ---------------------------------------


def test_nothing_listening_is_unreachable_and_quick():
    started = time.monotonic()

    with pytest.raises(moonraker.MoonrakerUnreachable):
        moonraker.fetch_server_info(_closed_port_url())

    assert time.monotonic() - started < 1.0


def test_a_printer_that_never_answers_is_unreachable_after_the_timeout(fake_moonraker, monkeypatch):
    monkeypatch.setattr(moonraker, "SERVER_INFO_TIMEOUT", 0.2)
    printer = fake_moonraker()
    printer.delay = 1.0

    with pytest.raises(moonraker.MoonrakerUnreachable):
        moonraker.fetch_server_info(printer.url)


def test_an_http_error_is_an_error_and_never_repeats_the_body(fake_moonraker):
    """Moonraker serves stored credentials in clear text from at least one
    endpoint, and server.log is tailed into a WebUI page. So an error says
    what failed and nothing that came back."""
    printer = fake_moonraker()
    printer.override["/server/info"] = (500, b'{"error": "hunter2"}')

    with pytest.raises(moonraker.MoonrakerError) as caught:
        moonraker.fetch_server_info(printer.url)

    assert not isinstance(caught.value, moonraker.MoonrakerUnreachable)
    assert "HTTP 500" in str(caught.value)
    assert "hunter2" not in str(caught.value)


def test_a_body_that_is_not_json_is_an_error(fake_moonraker):
    printer = fake_moonraker()
    printer.override["/server/info"] = (200, b"<html>Mainsail</html>")

    with pytest.raises(moonraker.MoonrakerError, match="did not return JSON"):
        moonraker.fetch_server_info(printer.url)


def test_json_without_a_result_is_an_error(fake_moonraker):
    printer = fake_moonraker()
    printer.override["/server/info"] = (200, b'{"error": {"code": 404}}')

    with pytest.raises(moonraker.MoonrakerError, match="returned no result"):
        moonraker.fetch_server_info(printer.url)


# --- redirects, size and time --------------------


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_a_redirect_is_refused_and_never_followed(fake_moonraker, status):
    """urllib's default opener followed a redirect and copied X-Api-Key
    to wherever it pointed - another host, or /printer/emergency_stop on
    the printer itself. The allow-list was checked before the first
    request and never again."""
    printer = fake_moonraker()
    elsewhere = fake_moonraker()
    printer.override["/server/info"] = (status, b"")
    printer.override_headers["/server/info"] = {"Location": f"{elsewhere.url}/printer/emergency_stop"}

    with pytest.raises(moonraker.MoonrakerError) as caught:
        moonraker.fetch_server_info(printer.url, api_key="SECRET-KEY")

    assert not isinstance(caught.value, moonraker.MoonrakerUnreachable)
    assert "redirect" in str(caught.value)
    assert elsewhere.url not in str(caught.value)
    assert printer.paths_requested == [("GET", "/server/info")]
    assert elsewhere.requests == []


def test_a_same_host_redirect_to_a_path_off_the_list_is_refused_too(fake_moonraker):
    printer = fake_moonraker()
    printer.override["/printer/objects/query"] = (302, b"")
    printer.override_headers["/printer/objects/query"] = {"Location": "/printer/emergency_stop"}

    with pytest.raises(moonraker.MoonrakerError, match="redirect"):
        moonraker.fetch_status(printer.url)

    assert ("GET", "/printer/emergency_stop") not in printer.paths_requested


def test_the_environments_proxy_is_not_used(fake_moonraker, monkeypatch):
    """An http_proxy in the server's environment would receive every
    request, key and all. Pointed at a closed port here: if the module
    used it, the call would fail as unreachable."""
    printer = fake_moonraker()
    monkeypatch.setenv("http_proxy", _closed_port_url())
    monkeypatch.setenv("HTTP_PROXY", _closed_port_url())
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    # urlopen builds its opener once and caches it, reading the proxy
    # variables then; clear the cache so a module using it would see them.
    monkeypatch.setattr(urllib.request, "_opener", None)

    assert moonraker.fetch_server_info(printer.url)["klippy_state"] == "ready"


def test_an_oversized_answer_is_an_error(fake_moonraker, monkeypatch):
    monkeypatch.setattr(moonraker, "SMALL_RESPONSE_BYTES", 1000)
    printer = fake_moonraker()
    printer.override["/server/info"] = (200, b'{"result": {"x": "' + b"a" * 5000 + b'"}}')

    with pytest.raises(moonraker.MoonrakerError, match="more than"):
        moonraker.get_json(
            printer.url, "/server/info", timeout=3.0, max_bytes=moonraker.SMALL_RESPONSE_BYTES
        )


def test_the_history_may_be_larger_than_a_status_answer(fake_moonraker):
    printer = fake_moonraker()
    printer.jobs = [_job(job_id=f"{i:06d}", start=1_700_000_000.0 + i, filename="x" * 400) for i in range(3000)]

    jobs = moonraker.fetch_history(printer.url)

    assert len(jobs) == 3000  # ~1.3 MB, over the 1 MB a status answer may be


def test_an_answer_trickled_out_is_given_up_on(fake_moonraker, monkeypatch):
    """The timeouts are per socket operation, so a body sent a byte at a
    time used to hold the thread for as long as the trickle lasted."""
    monkeypatch.setattr(moonraker, "SMALL_READ_DEADLINE", 0.3)
    printer = fake_moonraker()
    printer.trickle = 0.05
    started = time.monotonic()

    with pytest.raises(moonraker.MoonrakerUnreachable, match="took longer"):
        moonraker.get_json(printer.url, "/server/info", timeout=3.0, read_deadline=moonraker.SMALL_READ_DEADLINE)

    assert time.monotonic() - started < 2.0


def test_headers_sent_a_line_at_a_time_are_held_to_the_deadline(trickled_headers):
    """The deadline used to start once the headers were in. The server
    here sends 40 header lines 0.05 s apart and then a good answer, which
    only a call that waits past its deadline gets."""
    url = trickled_headers(body=b'{"result": {"klippy_state": "ready"}}')

    with pytest.raises(moonraker.MoonrakerUnreachable, match="took longer than 0.3 s"):
        moonraker.get_json(url, "/server/info", timeout=3.0, read_deadline=0.3)


def test_json_nested_deeper_than_the_parser_goes_is_no_answer(fake_moonraker):
    """json.loads raises RecursionError, which is no ValueError."""
    printer = fake_moonraker()
    printer.override["/server/info"] = (200, b"[" * 100_000 + b"]" * 100_000)

    with pytest.raises(moonraker.MoonrakerError, match="did not return JSON"):
        moonraker.fetch_server_info(printer.url)


def test_unreachable_is_still_a_moonraker_error():
    """So a caller that only wants 'did it work' catches one thing."""
    assert issubclass(moonraker.MoonrakerUnreachable, moonraker.MoonrakerError)


# --- the address a person types ---------------------------------------


@pytest.mark.parametrize(
    ("typed", "stored"),
    [
        # What gets copied out of Mainsail's tab: both real printers answer
        # at their bare hostname, through Mainsail's own proxy.
        ("core_3_wired.home", "http://core_3_wired.home"),
        ("192.0.2.74:7125", "http://192.0.2.74:7125"),
        ("  http://printer.home/  ", "http://printer.home"),
        ("https://printer.example/moonraker/", "https://printer.example/moonraker"),
    ],
)
def test_an_address_is_normalised_without_inventing_a_port(typed, stored):
    assert moonraker.normalize_url(typed) == stored


@pytest.mark.parametrize("typed", ["ftp://printer", "http://", "http://printer/?x=1", "http://printer/#top"])
def test_an_address_that_cannot_be_a_moonraker_is_refused(typed):
    with pytest.raises(ValueError):
        moonraker.normalize_url(typed)


# --- live status ------------------------------------------------------


def test_status_reads_what_a_printing_printer_says(fake_moonraker):
    printer = fake_moonraker()
    printer.objects["print_stats"] = {
        "state": "printing",
        "filename": "Jobs/gilet.gcode",
        "print_duration": 1830.0,
        "info": {"current_layer": 40, "total_layer": 207},
    }
    printer.objects["virtual_sdcard"] = {"progress": 0.62}
    printer.objects["extruder"] = {"temperature": 214.6, "target": 215.0}

    status = moonraker.fetch_status(printer.url)

    assert (status.klippy_state, status.state, status.filename) == ("ready", "printing", "Jobs/gilet.gcode")
    assert (status.progress, status.current_layer, status.total_layer) == (0.62, 40, 207)
    assert status.extruder == (214.6, 215.0)


def test_status_never_reads_print_stats_unless_klipper_is_ready(fake_moonraker):
    """With Klipper in `shutdown`, the objects query still answers 200 and
    says `standby` - which reads exactly like a healthy idle printer. So
    the second request is never made."""
    printer = fake_moonraker()
    printer.klippy_state = "shutdown"

    status = moonraker.fetch_status(printer.url)

    assert (status.klippy_state, status.state) == ("shutdown", None)
    assert printer.paths_requested == [("GET", "/server/info")]


def test_status_says_so_when_klipper_is_not_even_connected(fake_moonraker):
    printer = fake_moonraker()
    printer.klippy_connected = False

    assert moonraker.fetch_status(printer.url).klippy_state == "disconnected"


def test_status_tolerates_a_printer_without_a_heated_bed(fake_moonraker):
    """An object the printer does not have is simply absent from the answer."""
    printer = fake_moonraker()
    del printer.objects["heater_bed"], printer.objects["display_status"]

    status = moonraker.fetch_status(printer.url)

    assert status.bed is None and status.message is None
    assert status.extruder == (26.4, 0.0)


def test_status_asks_for_named_fields_only(fake_moonraker):
    printer = fake_moonraker()

    moonraker.fetch_status(printer.url)

    _, path, query, _ = printer.requests[1]
    assert path == "/printer/objects/query"
    assert query == moonraker.STATUS_FIELDS


def test_the_status_path_did_not_let_anything_else_in():
    """One path joined the allow-list for live status, and only one; one
    more for a print's ETA, and only that one."""
    assert moonraker.READ_ONLY_PATHS == {
        "/server/info",
        "/server/history/list",
        "/printer/objects/query",
        "/server/files/metadata",
    }
    with pytest.raises(ValueError):
        moonraker.get_json("http://127.0.0.1:9", "/printer/emergency_stop", timeout=1)


# --- a print's ETA -----------------------------


def test_status_reads_the_slicers_progress_and_the_filament_used(fake_moonraker):
    printer = fake_moonraker()
    printer.objects["print_stats"] = {
        "state": "printing", "filename": "a.gcode", "print_duration": 2872.0, "filament_used": 15774.57, "info": {},
    }
    printer.objects["display_status"] = {"message": None, "progress": 0.42}
    printer.objects["virtual_sdcard"] = {"progress": 0.4295}

    status = moonraker.fetch_status(printer.url)

    assert (status.display_progress, status.progress, status.filament_used) == (0.42, 0.4295, 15774.57)
    query = next(q for _, path, q, _ in printer.requests if path == "/printer/objects/query")
    assert query["print_stats"] == "state,filename,print_duration,filament_used,info"
    assert query["display_status"] == "message,progress"


def test_a_files_estimate_is_one_allow_listed_get(fake_moonraker):
    """The header Moonraker parsed: a real file's two numbers, read from a
    1.2 KB answer on a real printer."""
    printer = fake_moonraker()
    printer.files["Hardware/Top Side Mount_1h55m.gcode"] = {
        "estimated_time": 6893, "filament_total": 36563.41, "slicer": "PrusaSlicer",
    }

    estimate = moonraker.fetch_file_estimate(printer.url, "Hardware/Top Side Mount_1h55m.gcode", api_key="k3y")

    assert estimate == moonraker.FileEstimate(estimated_time=6893.0, filament_total=36563.41)
    [(method, path, query, headers)] = printer.requests
    assert (method, path) == ("GET", "/server/files/metadata")
    assert query == {"filename": "Hardware/Top Side Mount_1h55m.gcode"}
    assert headers["X-Api-Key"] == "k3y"


def test_a_header_without_the_estimates_reads_as_none(fake_moonraker):
    printer = fake_moonraker()
    printer.files["by hand.gcode"] = {"size": 1024}

    assert moonraker.fetch_file_estimate(printer.url, "by hand.gcode") == moonraker.FileEstimate()


def test_a_file_moonraker_does_not_know_is_an_error(fake_moonraker):
    printer = fake_moonraker()

    with pytest.raises(moonraker.MoonrakerError, match="HTTP 404"):
        moonraker.fetch_file_estimate(printer.url, "gone.gcode")
