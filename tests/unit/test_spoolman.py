"""Reading a household's Spoolman, and writing nothing into it but the
setup's fields (omnichest3d/spoolman.py).

Against a real HTTP server (the `fake_spoolman` fixture in
tests/conftest.py), because what matters is what crosses the socket: a
connected Spoolman is the household's source of truth, and the tool writes
into it only the fields the setup adds.
"""

import socket
import time

import pytest

from omnichest3d import spoolman


def _closed_port_url() -> str:
    """An address nothing listens on: a Spoolman that is off, minus the
    wait for a timeout."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return f"http://127.0.0.1:{port}"


def _field(key, name, field_type="text", order=0, **extra):
    return {"key": key, "name": name, "field_type": field_type, "order": order, **extra}


# --- the lists -----------------------------------------------------------


def test_the_reads_are_the_plans_and_nothing_else():
    assert spoolman.READ_PATHS == {
        "/api/v1/info",
        "/api/v1/health",
        "/api/v1/filament",
        "/api/v1/spool",
        "/api/v1/field/filament",
        "/api/v1/field/spool",
        "/api/v1/setting/currency",
    }


def test_a_path_not_on_the_list_is_refused_before_anything_is_sent(fake_spoolman):
    server = fake_spoolman()

    for path in ("/api/v1/vendor", "/api/v1/spool/1", "/api/v1/export/spools", "/api/v1/info/"):
        with pytest.raises(ValueError, match="not a path this module reads"):
            spoolman.get(server.url, path)

    assert server.requests == []


def test_the_only_write_is_a_field_the_setup_defines(fake_spoolman):
    server = fake_spoolman()

    for entity, key in (("spool", "location"), ("vendor", "omnichest_state"), ("filament", "omnichest_state")):
        with pytest.raises(ValueError, match="not one the setup adds"):
            spoolman.add_field(server.url, entity, key, order=0)

    assert server.requests == []


def test_the_setup_fields_are_the_plans():
    """Format on the spool with Spool as its default, every key an
    `omnichest_` one so none takes a household's own name."""
    said = {(field.entity, field.key): (field.name, field.field_type) for field in spoolman.SETUP_FIELDS}

    assert said == {
        ("filament", "omnichest_color_family"): ("Color family", "choice"),
        ("filament", "omnichest_url"): ("Maker's page", "text"),
        ("filament", "omnichest_dry_first"): ("Dry first", "boolean"),
        ("spool", "omnichest_state"): ("State", "choice"),
        ("spool", "omnichest_format"): ("Format", "choice"),
        ("spool", "omnichest_dry_first"): ("Dry first", "boolean"),
        ("spool", "omnichest_shop"): ("Shop", "text"),
        ("spool", "omnichest_bought"): ("Date bought", "datetime"),
        ("spool", "omnichest_emptied"): ("Emptied", "datetime"),
    }
    by_key = {(field.entity, field.key): field for field in spoolman.SETUP_FIELDS}
    assert by_key["spool", "omnichest_state"].choices == ("Ordered", "Unopened", "Opened")
    assert by_key["spool", "omnichest_format"].default == "Spool"
    assert len(by_key["filament", "omnichest_color_family"].choices) == 18


# --- looking -------------------------------------------------------------


def test_a_look_is_its_version_its_counts_and_the_tools_fields(fake_spoolman):
    server = fake_spoolman()
    server.filaments = [{"id": n} for n in range(3)]
    server.spools = [{"id": 1}, {"id": 2}, {"id": 3}, {"id": 4, "archived": True}]
    server.fields["spool"] = [_field("omnichest_state", "State", "choice", choices=["Ordered"])]

    look = spoolman.look(server.url)

    assert (look.version, look.filaments, look.spools) == ("0.27.1", 3, 4)
    assert [field.key for field in look.fields.present] == ["omnichest_state"]
    assert len(look.fields.missing) == len(spoolman.SETUP_FIELDS) - 1
    # Reads only, each on the list; the counts ask for one record.
    assert server.writes == []
    assert {path for _, path, _, _ in server.requests} <= spoolman.READ_PATHS
    lists = ("/api/v1/filament", "/api/v1/spool")
    assert {query.get("limit") for _, path, query, _ in server.requests if path in lists} == {"1"}


def test_a_spoolman_that_does_not_say_its_count_is_counted_whole(fake_spoolman):
    server = fake_spoolman()
    server.counts = False
    server.filaments = [{"id": n} for n in range(5)]
    server.spools = [{"id": 1, "archived": True}, {"id": 2}]

    assert (spoolman.count_filaments(server.url), spoolman.count_spools(server.url)) == (5, 2)


def test_a_spoolman_that_keeps_no_fields_of_its_own_is_read_all_the_same(fake_spoolman):
    """No version is refused; the page names what it lacks."""
    server = fake_spoolman()
    server.override["/api/v1/field/filament"] = (404, b'{"detail": "Not Found"}')

    look = spoolman.look(server.url)

    assert look.version == "0.27.1" and look.fields is None


# --- the setup -------------------------------------------------------------


def test_the_setup_adds_only_what_is_missing_and_leaves_the_rest_alone(fake_spoolman):
    """A field Spoolman already has, under one of the tool's keys or a
    household's own, is never posted, so never changed - here a State with
    an extra choice, which Spoolman's POST would have replaced."""
    server = fake_spoolman()
    choices = ["Ordered", "Unopened", "Opened", "Empty"]
    own_state = _field("omnichest_state", "State", "choice", order=0, choices=choices)
    server.fields["spool"] = [own_state, _field("colour_name", "Color name", order=3)]

    result = spoolman.run_setup(server.url)

    posted = [path for method, path, _ in server.writes]
    assert posted == [
        "/api/v1/field/filament/omnichest_color_family",
        "/api/v1/field/filament/omnichest_url",
        "/api/v1/field/filament/omnichest_dry_first",
        "/api/v1/field/spool/omnichest_format",
        "/api/v1/field/spool/omnichest_dry_first",
        "/api/v1/field/spool/omnichest_shop",
        "/api/v1/field/spool/omnichest_bought",
        "/api/v1/field/spool/omnichest_emptied",
    ]
    assert [field.key for field in result.added] == [path.rsplit("/", 1)[1] for path in posted]
    assert result.refused == ()
    assert own_state in server.fields["spool"]
    # After a household's own, in the setup's order.
    order = {path.rsplit("/", 1)[1]: body["order"] for _, path, body in server.writes}
    assert [order[key] for key in ("omnichest_format", "omnichest_dry_first", "omnichest_shop")] == [4, 5, 6]
    assert order["omnichest_color_family"] == 0


def test_the_setup_sends_spoolmans_own_definitions(fake_spoolman):
    """As 0.27.1 took them: a choice is one choice, and a default is
    JSON text, so Format's is "\\"Spool\\""."""
    server = fake_spoolman()

    spoolman.run_setup(server.url)

    bodies = {path: body for _, path, body in server.writes}
    assert bodies["/api/v1/field/spool/omnichest_format"] == {
        "name": "Format",
        "field_type": "choice",
        "order": 1,
        "choices": ["Spool", "Refill", "Sample"],
        "multi_choice": False,
        "default_value": '"Spool"',
    }
    assert bodies["/api/v1/field/spool/omnichest_bought"] == {
        "name": "Date bought", "field_type": "datetime", "order": 4
    }


def test_a_second_setup_writes_nothing(fake_spoolman):
    server = fake_spoolman()
    spoolman.run_setup(server.url)
    server.requests.clear()

    result = spoolman.run_setup(server.url)

    assert result.added == () and server.writes == []
    assert spoolman.tool_fields(server.url).missing == ()


def test_a_field_spoolman_refuses_is_named_and_the_others_are_added(fake_spoolman):
    server = fake_spoolman()
    server.refused = {"omnichest_shop"}

    result = spoolman.run_setup(server.url)

    assert [(field.key, exc.status) for field, exc in result.refused] == [("omnichest_shop", 422)]
    assert len(result.added) == len(spoolman.SETUP_FIELDS) - 1


# --- failures ------------------------------------------------------------


def test_nothing_answering_is_unreachable_at_once():
    started = time.monotonic()

    with pytest.raises(spoolman.SpoolmanUnreachable):
        spoolman.look(_closed_port_url())

    assert time.monotonic() - started < 2


def test_a_redirect_is_never_followed(fake_spoolman):
    """Whatever answers at a mistyped address must not send the server to
    another path, or another host."""
    server = fake_spoolman()
    server.override["/api/v1/info"] = (307, b"")
    server.override_headers["/api/v1/info"] = {"Location": f"{server.url}/api/v1/elsewhere"}

    with pytest.raises(spoolman.SpoolmanError) as caught:
        spoolman.look(server.url)

    assert caught.value.redirect and caught.value.status == 307
    assert [path for _, path, _, _ in server.requests] == ["/api/v1/info"]


def test_a_login_is_told_by_its_status_and_no_answer_is_repeated(fake_spoolman):
    server = fake_spoolman()
    server.override["/api/v1/info"] = (401, b'{"detail": "the password is hunter2"}')

    with pytest.raises(spoolman.SpoolmanError) as caught:
        spoolman.look(server.url)

    assert caught.value.status == 401
    assert "hunter2" not in str(caught.value)


def test_an_answer_that_is_not_json_is_not_spoolmans(fake_spoolman):
    server = fake_spoolman()
    server.override["/api/v1/info"] = (200, b"<html>a router's login page</html>")

    with pytest.raises(spoolman.SpoolmanError, match="did not return JSON") as caught:
        spoolman.look(server.url)

    assert caught.value.status is None and "router" not in str(caught.value)


def test_an_answer_past_the_cap_is_refused(fake_spoolman, monkeypatch):
    server = fake_spoolman()
    server.filaments = [{"id": n, "name": "x" * 100} for n in range(50)]
    monkeypatch.setattr(spoolman, "MAX_RESPONSE_BYTES", 1000)

    with pytest.raises(spoolman.SpoolmanError, match="more than 1,000 bytes"):
        spoolman.get(server.url, "/api/v1/filament")


def test_headers_sent_a_line_at_a_time_are_held_to_the_deadline(trickled_headers, monkeypatch):
    """The deadline used to start once the headers were in, so headers
    sent a line a second held the call for as long as they went on. The
    server here sends 40 lines 0.05 s apart and then a good answer,
    which only a call that waits past its deadline gets."""
    monkeypatch.setattr(spoolman, "READ_DEADLINE", 0.3)
    url = trickled_headers(body=b'{"status": "healthy"}')

    with pytest.raises(spoolman.SpoolmanUnreachable, match="took longer than 0.3 s"):
        spoolman.get(url, "/api/v1/health")


def test_json_nested_deeper_than_the_parser_goes_is_not_spoolmans(fake_spoolman):
    """json.loads raises RecursionError, which is no ValueError, so it
    got past the page and the heartbeat as a traceback."""
    server = fake_spoolman()
    server.override["/api/v1/info"] = (200, b"[" * 100_000 + b"]" * 100_000)

    with pytest.raises(spoolman.SpoolmanError, match="did not return JSON") as caught:
        spoolman.look(server.url)

    assert caught.value.status is None


def test_a_field_whose_key_is_not_text_is_no_field(fake_spoolman):
    """A key that is a list or an object went into a set, and Admin ->
    Settings answered 500 before the setup posted anything."""
    server = fake_spoolman()
    server.fields = {
        "filament": [
            _field(["a list"], "Listed", order=0),
            _field({"an": "object"}, "Object", order=1),
            _field(7, "Numbered", order=2),
            _field("omnichest_url", "Maker's page", order=3),
        ],
        "spool": [],
    }

    assert [field["name"] for field in spoolman.fetch_fields(server.url, "filament")] == ["Maker's page"]
    fields = spoolman.look(server.url).fields
    assert [(f.entity, f.key) for f in fields.present] == [("filament", "omnichest_url")]
    result = spoolman.run_setup(server.url)
    assert [(f.entity, f.key) for f in result.added] == [
        (f.entity, f.key) for f in spoolman.SETUP_FIELDS if f.key != "omnichest_url" or f.entity != "filament"
    ]
    assert all(path.startswith("/api/v1/field/") for _, path, _ in server.writes)


# --- the address -----------------------------------------------------------


@pytest.mark.parametrize(
    "typed, kept",
    [
        ("", ""),
        ("   ", ""),
        ("192.0.2.10:7912", "http://192.0.2.10:7912"),
        ("http://192.0.2.10:7912/", "http://192.0.2.10:7912"),
        ("https://spoolman.example", "https://spoolman.example"),
        ("http://192.0.2.10:7912/?sel=spool:24", "http://192.0.2.10:7912"),
        ("http://192.0.2.10:7912/api/v1", "http://192.0.2.10:7912"),
        ("http://192.0.2.10:7912/api/v1/", "http://192.0.2.10:7912"),
        ("http://192.0.2.10/spoolman/", "http://192.0.2.10/spoolman"),
    ],
)
def test_an_address_is_kept_as_spoolman_answers_at_it(typed, kept):
    assert spoolman.normalize_url(typed) == kept


@pytest.mark.parametrize(
    "typed, reason",
    [
        ("ftp://192.0.2.10", "starts with http:// or https://"),
        ("http://", "no computer's name or address"),
        ("http://me:secret@192.0.2.10:7912", "no user name or password"),
        ("http://192.0.2.10:port", "port is not a number"),
    ],
)
def test_an_address_that_is_not_one_is_refused_with_the_reason(typed, reason):
    with pytest.raises(ValueError, match=reason):
        spoolman.normalize_url(typed)
