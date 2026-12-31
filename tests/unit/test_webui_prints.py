"""The print archive on screen (webui/routes_prints.py).

The print archive's pages (architecture.md, "The print archive"). The chooser
is the part that matters most: it is the only place in the WebUI that writes a
link, and the whole component's rule - a wrong link is worse than no link -
only holds if "none of these" is a real answer that a user can give and the
tool then respects.
"""

import re

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.webui.auth import hash_password
from omnichest3d.execution.print_links import link_print_job_objects
from omnichest3d.rendering.print_job_metadata import PrintJobMetadata, PrintedObject
from omnichest3d.webui.app import create_app


def _print_job_count(conn) -> int:
    """How many print jobs the database holds."""
    return conn.execute("SELECT COUNT(*) FROM print_jobs").fetchone()[0]


def _config(tmp_path) -> Config:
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
def config(tmp_path):
    return _config(tmp_path)


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        yield c


def _csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match
    return match.group(1)


def _login(client, display_name="owner", password="testpass123", role="admin"):
    page = client.get("/setup")
    if page.status_code == 200 and "/setup" in page.text:
        client.post(
            "/setup",
            data={
                "display_name": display_name,
                "password": password,
                "confirm_password": password,
                "csrf_token": _csrf(page.text),
            },
            follow_redirects=False,
        )
        return
    login = client.get("/login")
    client.post(
        "/login",
        data={"display_name": display_name, "password": password, "csrf_token": _csrf(login.text)},
        follow_redirects=False,
    )


def _conn(config):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    return conn


def _job(conn, path, *names, **fields):
    values = {
        "slicer": "PrusaSlicer 2.8.1+win64",
        "print_seconds": 13595,
        "material_g": 101.5,
        "filament_type": "PETG",
        "filament_colour": "#FF0000",
        "printer_profile": "RatRig V-Core-3-500 - 0.6mm Nozzle",
        "layer_height_mm": 0.2,
        "nozzle_mm": 0.6,
        "objects": tuple(PrintedObject(n, 1) for n in names),
        "settings": {"layer_height": "0.2"},
    }
    values.update(fields)
    return library_db.upsert_print_job(
        conn,
        path=path,
        size_bytes=1,
        modified_at="2026-09-07T00:00:00+00:00",
        metadata=PrintJobMetadata(**values),
    )


def _pack(conn, config, name, models):
    dest = config.stl_out_path / "_UNSORTED" / name
    dest.mkdir(parents=True, exist_ok=True)
    with conn:
        pack_id = conn.execute(
            """
            INSERT INTO packs (unit_id, display_name, kind, stl_out_path, source_names,
                               run_id, accepted_at, category)
            VALUES (?, ?, 'single_archive', ?, '[]', 'run-1', '2026-09-07T00:00:00+00:00', '_UNSORTED')
            """,
            (f"unit-{name}", name, str(dest)),
        ).lastrowid
        for model in models:
            conn.execute(
                "INSERT INTO models (pack_id, relative_path, ext, size_bytes) VALUES (?, ?, 'stl', 1)",
                (pack_id, model),
            )
    return pack_id


# --- the list ----------------------------------------------------------


def test_a_print_whose_models_could_be_several_carries_a_mark_that_shows(client, config):
    """The mark had no background, so in the light theme it was white on white."""
    conn = _conn(config)
    job_id = _job(conn, "/archive/vase.gcode", "VaseV914.stl")
    conn.execute("UPDATE print_job_objects SET link_state = 'ambiguous' WHERE print_job_id = ?", (job_id,))
    conn.commit()
    _login(client)

    page = client.get("/prints").text

    assert '<span class="badge badge-reason" title="1 object could come from several packs">?</span>' in page
    assert ".badge-reason {" in client.get("/static/style.css").text


def test_the_prints_page_lists_what_was_printed(client, config):
    conn = _conn(config)
    _job(conn, "/archive/vase.gcode", "VaseV914.stl")
    _login(client)

    page = client.get("/prints").text

    assert "vase.gcode" in page
    assert "VaseV914.stl" in page
    assert "RatRig V-Core-3-500 - 0.6mm Nozzle" in page
    assert "3h 46m" in page


def test_an_empty_archive_points_an_admin_to_the_scan(client):
    """The button on the page's own title row, where it pointed to the
    Import page."""
    _login(client)

    page = client.get("/prints").text

    assert "Nothing here yet. <strong>Scan for prints</strong>, above, reads" in " ".join(page.split())
    assert ">Scan for prints</button>" in page
    assert "/admin/import" not in page.split("<main", 1)[-1]


def test_a_viewer_sees_the_prints_page_without_the_scan(client, config):
    """A plain user sees the page as before: no button, no panel, no word
    of the scan in its (?), and no pointer to a page only an admin opens."""
    conn = _conn(config)
    _login(client)
    csrf = _csrf(client.get("/prints").text)
    client.post("/admin/print-archive/scan", data={"csrf_token": csrf}, follow_redirects=False)
    viewer_id = library_db.add_user(conn, "family", role="viewer")
    library_db.set_user_password_hash(conn, viewer_id, hash_password("familypass123"))
    client.post("/logout", data={"csrf_token": csrf}, follow_redirects=False)
    client.cookies.delete("omnichest_session")
    _login(client, display_name="family", password="familypass123")

    page = client.get("/prints").text

    assert "Nothing here yet." in page
    for admins_only in ("/admin/print-archive/scan", "Scan for prints", "print-archive-job-status", "The scan reads"):
        assert admins_only not in page
    assert "/admin/import" not in page.split("<main", 1)[-1]


def test_the_printer_chips_filter(client, config):
    conn = _conn(config)
    _job(conn, "/archive/a.gcode", "a.stl", printer_profile="V-Minion")
    _job(conn, "/archive/b.gcode", "b.stl", printer_profile="V-Core 3")
    _login(client)

    page = client.get("/prints?printer=V-Minion").text

    assert "a.gcode" in page
    assert "b.gcode" not in page


def test_the_filament_chips_filter(client, config):
    conn = _conn(config)
    _job(conn, "/archive/petg.gcode", "a.stl", filament_type="PETG")
    _job(conn, "/archive/pla.gcode", "b.stl", filament_type="PLA")
    _login(client)

    page = client.get("/prints?filament=PLA").text

    assert "pla.gcode" in page
    assert "petg.gcode" not in page


def test_search_matches_the_objects_a_job_printed_not_just_its_filename(client, config):
    """A person looking for "benchy" may be thinking of the plate or the
    file, and the two are very often named differently."""
    conn = _conn(config)
    _job(conn, "/archive/plate-17.gcode", "3DBenchy.stl")
    _job(conn, "/archive/other.gcode", "Vase.stl")
    _login(client)

    page = client.get("/prints?q=benchy").text

    assert "plate-17.gcode" in page
    assert "other.gcode" not in page


def test_the_page_needs_a_login(client, config):
    _conn(config)

    assert client.get("/prints", follow_redirects=False).status_code in (302, 303, 401, 403)


# --- one job ------------------------------------------------------------


def test_a_job_page_shows_its_settings_and_its_plate(client, config):
    conn = _conn(config)
    job_id = _job(conn, "/archive/vase.gcode", "VaseV914.stl", settings={"fill_pattern": "gyroid"})
    _login(client)

    page = client.get(f"/prints/{job_id}").text

    assert "VaseV914.stl" in page
    assert "PETG" in page
    assert "fill_pattern" in page and "gyroid" in page


def test_a_job_page_says_when_its_object_list_may_be_short(client, config):
    conn = _conn(config)
    job_id = _job(conn, "/archive/big.gcode", "a.stl", objects_complete=False)
    _login(client)

    assert "may be incomplete" in client.get(f"/prints/{job_id}").text


def test_a_missing_job_is_a_404(client, config):
    _conn(config)
    _login(client)

    assert client.get("/prints/999").status_code == 404


def test_the_preview_is_served_and_revalidates(client, config):
    conn = _conn(config)
    job_id = _job(conn, "/archive/vase.gcode", "a.stl")
    library_db.record_print_job_preview(conn, job_id, b"RIFF----WEBPVP8 ")
    _login(client)

    first = client.get(f"/print-previews/{job_id}")
    assert first.status_code == 200
    assert first.content == b"RIFF----WEBPVP8 "

    again = client.get(f"/print-previews/{job_id}", headers={"If-None-Match": first.headers["etag"]})
    assert again.status_code == 304


def test_a_job_with_no_preview_is_a_404_that_is_not_cached(client, config):
    """A scan later fills it in, and a 404 held for a week would outlive
    the scan that fixes it."""
    conn = _conn(config)
    job_id = _job(conn, "/archive/vase.gcode", "a.stl")
    _login(client)

    response = client.get(f"/print-previews/{job_id}")

    assert response.status_code == 404
    assert "Cache-Control" not in response.headers


# --- settling an ambiguous object ---------------------------------------


def _ambiguous(conn, config):
    """One job whose object could be either of two packs."""
    first = _pack(conn, config, "Kit A", ["Base.stl"])
    second = _pack(conn, config, "Kit B", ["Base.stl"])
    job_id = _job(conn, "/archive/job.gcode", "Base.stl")
    link_print_job_objects(config)
    return job_id, first, second


def test_an_ambiguous_object_offers_its_candidates(client, config):
    conn = _conn(config)
    job_id, _, _ = _ambiguous(conn, config)
    _login(client)

    page = client.get(f"/prints/{job_id}").text

    assert "could be several packs" in page
    assert "Kit A" in page and "Kit B" in page
    assert "none of these" in page


def test_choosing_a_pack_settles_it_for_good(client, config):
    conn = _conn(config)
    job_id, first, _ = _ambiguous(conn, config)
    _login(client)
    object_id = library_db.list_print_job_objects(conn, job_id)[0]["id"]
    csrf = _csrf(client.get(f"/prints/{job_id}").text)

    posted = client.post(
        f"/prints/{job_id}/objects/{object_id}/link",
        data={"csrf_token": csrf, "pack_id": str(first)},
        follow_redirects=False,
    )

    assert posted.status_code == 303
    row = library_db.list_print_job_objects(_conn(config), job_id)[0]
    assert row["pack_id"] == first
    assert row["confirmed_at"] is not None
    # And the linking pass leaves it alone from now on.
    link_print_job_objects(config)
    assert library_db.list_print_job_objects(_conn(config), job_id)[0]["pack_id"] == first


def test_none_of_these_is_a_real_answer_and_sticks(client, config):
    """The reason schema 22 exists. `Base.stl` matching a thousand packs
    does not mean one of them is right, and an answer the tool then
    forgets is worse than no chooser at all - the next scan would put
    the question straight back."""
    conn = _conn(config)
    job_id, _, _ = _ambiguous(conn, config)
    _login(client)
    object_id = library_db.list_print_job_objects(conn, job_id)[0]["id"]
    csrf = _csrf(client.get(f"/prints/{job_id}").text)

    client.post(
        f"/prints/{job_id}/objects/{object_id}/link",
        data={"csrf_token": csrf, "pack_id": "0"},
        follow_redirects=False,
    )

    row = library_db.list_print_job_objects(_conn(config), job_id)[0]
    assert row["pack_id"] is None
    assert row["confirmed_at"] is not None

    result = link_print_job_objects(config)

    assert result.considered == 0
    after = library_db.list_print_job_objects(_conn(config), job_id)[0]
    assert after["link_state"] == "unmatched"
    assert after["confirmed_at"] is not None
    assert "you said it is not in the library" in client.get(f"/prints/{job_id}").text


def test_the_chooser_needs_a_csrf_token(client, config):
    conn = _conn(config)
    job_id, first, _ = _ambiguous(conn, config)
    _login(client)
    object_id = library_db.list_print_job_objects(conn, job_id)[0]["id"]

    response = client.post(
        f"/prints/{job_id}/objects/{object_id}/link",
        data={"csrf_token": "wrong", "pack_id": str(first)},
    )

    assert response.status_code == 403


def test_an_object_from_another_job_cannot_be_linked_through_this_one(client, config):
    """The object id is in the path beside a job id, so the two have to
    agree - otherwise the route is an id-guessing write."""
    conn = _conn(config)
    job_id, first, _ = _ambiguous(conn, config)
    other = _job(conn, "/archive/elsewhere.gcode", "Base.stl")
    other_object = library_db.list_print_job_objects(conn, other)[0]["id"]
    _login(client)
    csrf = _csrf(client.get(f"/prints/{job_id}").text)

    response = client.post(
        f"/prints/{job_id}/objects/{other_object}/link",
        data={"csrf_token": csrf, "pack_id": str(first)},
    )

    assert response.status_code == 404


def test_a_viewer_can_read_the_prints_but_not_settle_one(client, config):
    conn = _conn(config)
    job_id, first, _ = _ambiguous(conn, config)
    _login(client)
    object_id = library_db.list_print_job_objects(conn, job_id)[0]["id"]
    csrf = _csrf(client.get("/prints").text)
    viewer_id = library_db.add_user(conn, "family", role="viewer")
    library_db.set_user_password_hash(conn, viewer_id, hash_password("familypass123"))
    client.post("/logout", data={"csrf_token": csrf}, follow_redirects=False)
    client.cookies.delete("omnichest_session")
    _login(client, display_name="family", password="familypass123")

    page = client.get(f"/prints/{job_id}")
    assert page.status_code == 200
    assert "could be several packs" in page.text
    assert "none of these" not in page.text, "no chooser for an account that may not use it"

    refused = client.post(
        f"/prints/{job_id}/objects/{object_id}/link",
        data={"csrf_token": _csrf(page.text), "pack_id": str(first)},
    )
    assert refused.status_code == 403


# --- the model row ------------------------------------------------------


def test_a_model_row_shows_what_the_archive_says_without_claiming_success(client, config):
    """The evidence sits BESIDE Printed, never in it: a .gcode proves a
    plate was sliced, and a failed print leaves the same file behind as
    a good one."""
    conn = _conn(config)
    pack_id = _pack(conn, config, "Vases", ["VaseV914.stl"])
    _job(conn, "/archive/vase.gcode", "VaseV914.stl")
    link_print_job_objects(config)
    _login(client)

    page = client.get(f"/packs/{pack_id}").text

    assert "printed 1&times;" in page or "printed 1×" in page
    model = library_db.list_models_with_marks(_conn(config), pack_id, 1)[0]
    assert model["printed_status"] == "none", "the archive must not have set this"


def test_a_model_nothing_printed_shows_nothing(client, config):
    conn = _conn(config)
    pack_id = _pack(conn, config, "Vases", ["Untouched.stl"])
    _login(client)

    page = client.get(f"/packs/{pack_id}").text

    assert "printed-evidence" not in page


# --- the resin half ----------------------------------------------------


def _resin_job(conn, path="/archive/RESIN/turtle.pwmx", **fields):
    values = {
        "technology": "resin",
        "slicer": "Photon Workshop",
        "print_seconds": 6525,
        "material_cm3": 5.5,
        "material_cost": 0.18,
        "printer_profile": "Anycubic Photon Mono X",
        "layer_height_mm": 0.05,
        "filament_type": None,
        "filament_colour": None,
        "nozzle_mm": None,
        "settings": {
            "exposure_seconds": "3.2",
            "bottom_exposure_seconds": "40",
            "bottom_layers": "8",
            "layer_count": "221",
            "height_mm": "11.05",
            "resolution_x": "3840",
            "resolution_y": "2400",
            "pixel_size_um": "50",
        },
    }
    values.update(fields)
    return _job(conn, path, **values)


def test_a_resin_job_is_measured_in_millilitres(client, config):
    """Grams for filament, millilitres for resin - each in the unit its
    own files state."""
    conn = _conn(config)
    _resin_job(conn)
    _login(client)

    page = client.get("/prints").text

    assert "6 ml" in page, "the job's own row"
    assert "6 ml of resin" in page, "and the summary line, in milliliters because 5.5 ml is not 0.0 L"
    assert "of filament" not in page, "an archive with no filament in it claims none"


def test_the_summary_line_counts_both_materials_separately(client, config):
    conn = _conn(config)
    _job(conn, "/archive/vase.gcode", "VaseV914.stl", material_g=2000.0)
    _resin_job(conn, material_cm3=1500.0)
    _login(client)

    page = client.get("/prints").text

    assert "2.0 kg of filament" in page
    assert "1.5 L of resin" in page


def test_filtering_by_technology_leaves_the_other_kind_out(client, config):
    conn = _conn(config)
    _job(conn, "/archive/vase.gcode", "VaseV914.stl")
    _resin_job(conn)
    _login(client)

    page = client.get("/prints?technology=resin").text

    assert "turtle.pwmx" in page
    assert "vase.gcode" not in page
    assert "1 matching" in page


def test_a_resin_job_page_answers_resin_questions(client, config):
    """Exposure decides whether a resin print works; nozzle temperature
    and infill do not exist on a machine that cures a whole layer at
    once. Different rows, not the same rows half empty."""
    conn = _conn(config)
    job_id = _resin_job(conn)
    _login(client)

    page = client.get(f"/prints/{job_id}").text

    assert "<th>Resin</th>" in page
    assert "5.5 ml" in page
    assert "3.2 s" in page and "40 s for the first 8" in page
    assert "0.05 mm" in page and "&times; 221" in page and "11.05 mm tall" in page
    assert "3840 &times; 2400" in page
    assert "<th>Infill</th>" not in page
    assert "<th>Temperatures</th>" not in page


def test_a_resin_job_says_why_it_has_nothing_on_the_plate(client, config):
    """An empty objects table under "On the plate" would read as "the
    plate was empty". The file simply cannot say."""
    conn = _conn(config)
    job_id = _resin_job(conn)
    _login(client)

    page = client.get(f"/prints/{job_id}").text

    assert "rasterized layers" in page
    assert "<th>Object</th>" not in page, "no table at all, rather than an empty one"


def test_a_print_page_leaves_out_what_the_slicer_did_not_say(client, config):
    conn = _conn(config)
    job_id = _job(conn, "/archive/vase.gcode", "VaseV914.stl")
    conn.execute(
        "UPDATE print_jobs SET infill_percent = NULL, supports = NULL, nozzle_temp_c = NULL, bed_temp_c = 60,"
        " slicer = NULL WHERE id = ?",
        (job_id,),
    )
    conn.commit()
    _login(client)

    page = " ".join(client.get(f"/prints/{job_id}").text.split())

    assert "<th>Infill</th>" not in page and "<th>Supports</th>" not in page and "<th>Slicer</th>" not in page
    assert "<th>Temperatures</th><td>60&deg;C bed</td>" in page.replace("60.0", "60")


def test_an_fdm_job_page_is_unchanged_by_any_of_this(client, config):
    conn = _conn(config)
    job_id = _job(conn, "/archive/vase.gcode", "VaseV914.stl", infill_percent=15)
    _login(client)

    page = client.get(f"/prints/{job_id}").text

    assert "<th>Filament</th>" in page and "101.5 g" in page
    assert "<th>Infill</th>" in page
    assert "<th>Object</th>" in page and "VaseV914.stl" in page
    assert "<th>Resin</th>" not in page


# --- the three filter boxes --------------------------------------------


def _options(html: str, select_name: str) -> list[str]:
    """The option values of one <select>, in the order it offers them."""
    block = re.search(rf'<select[^>]*name="{select_name}".*?</select>', html, re.S)
    assert block, f"no {select_name} box on the page"
    return re.findall(r'<option value="([^"]*)"', block.group())


def test_the_page_offers_three_boxes_in_one_row(client, config):
    """Technology, then filament, then printer - the order they narrow
    each other in."""
    conn = _conn(config)
    _job(conn, "/archive/vase.gcode", "VaseV914.stl")
    _resin_job(conn)
    _login(client)

    page = client.get("/prints").text

    boxes = re.findall(r'<select id="([a-z]+)-select"', page)
    assert boxes == ["technology", "filament", "printer"]
    assert _options(page, "technology") == ["", "fdm", "resin"]
    assert "All technologies" in page and "All filaments" in page and "All printers" in page


def test_every_box_submits_the_others_with_it(client, config):
    """One form, so choosing a printer does not throw away the
    technology already chosen. Three forms would."""
    conn = _conn(config)
    _resin_job(conn)
    _login(client)

    page = client.get("/prints?technology=resin").text

    forms = re.findall(r'<form[^>]*class="print-filters"', page)
    assert len(forms) == 1
    assert 'onchange="this.form.requestSubmit()"' in page
    assert '<button type="submit">Search</button>' in page, "and a submit for the text box, and for no-JS"


def test_the_boxes_combine(client, config):
    conn = _conn(config)
    _job(conn, "/archive/petg.gcode", "A.stl", filament_type="PETG")
    _job(conn, "/archive/pla.gcode", "B.stl", filament_type="PLA")
    _job(conn, "/archive/other.gcode", "C.stl", filament_type="PETG", printer_profile="V-Minion")
    _login(client)

    page = client.get("/prints?technology=fdm&filament=PETG&printer=V-Minion").text

    assert "1 matching" in page
    assert "other.gcode" in page and "petg.gcode" not in page


def test_a_box_is_counted_inside_the_other_two(client, config):
    """What makes three boxes a filter rather than three ways to reach
    nothing: with Resin chosen, the printer box offers resin machines
    only. It must never filter on itself, though, or choosing a printer
    would leave that box offering only the printer already chosen."""
    conn = _conn(config)
    _job(conn, "/archive/vase.gcode", "VaseV914.stl", printer_profile="RatRig V-Core")
    _resin_job(conn)
    _login(client)

    everything = client.get("/prints").text
    assert _options(everything, "printer") == ["", "Anycubic Photon Mono X", "RatRig V-Core"]

    resin_only = client.get("/prints?technology=resin").text
    assert _options(resin_only, "printer") == ["", "Anycubic Photon Mono X"]

    one_printer = client.get("/prints?printer=RatRig+V-Core").text
    assert _options(one_printer, "printer") == ["", "Anycubic Photon Mono X", "RatRig V-Core"]


def test_a_chosen_value_the_others_rule_out_still_shows_in_its_box(client, config):
    """Resin and PETG select nothing at all. The box has to keep saying
    PETG anyway: showing "All filaments" over an empty table would be
    the page disagreeing with its own URL."""
    conn = _conn(config)
    _job(conn, "/archive/vase.gcode", "VaseV914.stl", filament_type="PETG")
    _resin_job(conn)
    _login(client)

    page = client.get("/prints?technology=resin&filament=PETG").text

    assert "PETG" in _options(page, "filament")
    assert "PETG (0)" in page
    assert "0 matching" in page


def test_reset_clears_the_boxes_and_keeps_the_rest(client, config):
    conn = _conn(config)
    _job(conn, "/archive/vase.gcode", "VaseV914.stl")
    _login(client)

    page = client.get("/prints?q=vase&technology=fdm&filament=PETG&sort=name").text

    reset = re.search(r'<a class="chip" href="([^"]*)"[^>]*>Reset</a>', page)
    assert reset, "no Reset control"
    assert reset.group(1) == "/prints?q=vase&amp;sort=name", "the boxes cleared, the text and the order kept"


# --- sorting by header --------------------------------------------------


def _rows(html: str) -> list[str]:
    return re.findall(r'<a href="/prints/\d+">([^<]+)</a>', html)


def test_every_column_header_sorts_by_its_own_column(client, config):
    conn = _conn(config)
    _job(conn, "/archive/vase.gcode", "VaseV914.stl")
    _login(client)

    page = client.get("/prints").text

    for key in ("name", "printer", "time", "material", "weight", "sliced"):
        assert f'href="/prints?sort={key}"' in page or key == "sliced", key
    assert "Sliced ↓" in page, "the default order is newest first, and the header says so"


def test_clicking_the_sorted_header_reverses_it(client, config):
    conn = _conn(config)
    _job(conn, "/archive/vase.gcode", "VaseV914.stl")
    _login(client)

    by_name = client.get("/prints?sort=name").text

    assert "Job ↑" in by_name, "a name ascends on its first click"
    assert 'href="/prints?sort=-name"' in by_name
    assert "Job ↓" in client.get("/prints?sort=-name").text


def test_the_rows_really_are_sorted(client, config):
    conn = _conn(config)
    _job(conn, "/archive/zebra.gcode", "Z.stl", print_seconds=100, material_g=9.0)
    _job(conn, "/archive/aardvark.gcode", "A.stl", print_seconds=900, material_g=1.0)
    _login(client)

    assert _rows(client.get("/prints?sort=name").text) == ["aardvark.gcode", "zebra.gcode"]
    assert _rows(client.get("/prints?sort=-name").text) == ["zebra.gcode", "aardvark.gcode"]
    assert _rows(client.get("/prints?sort=time").text) == ["aardvark.gcode", "zebra.gcode"]
    assert _rows(client.get("/prints?sort=weight").text) == ["zebra.gcode", "aardvark.gcode"]


def test_the_name_order_is_the_file_name_not_the_path(client, config):
    """The column shows the basename, so an order built from the whole
    path would put Zebra above Aardvark because of the folder above
    them."""
    conn = _conn(config)
    _job(conn, "/archive/AAA/zebra.gcode", "Z.stl")
    _job(conn, "/archive/ZZZ/aardvark.gcode", "A.stl")
    _login(client)

    assert _rows(client.get("/prints?sort=name").text) == ["aardvark.gcode", "zebra.gcode"]


def test_rows_that_state_nothing_sort_last_whichever_way(client, config):
    """A third of this archive states no filament and no weight. A
    column of blanks at the top is not an order anybody asked for."""
    conn = _conn(config)
    _job(conn, "/archive/known.gcode", "A.stl", filament_type="PETG")
    _job(conn, "/archive/unknown.gcode", "B.stl", filament_type=None)
    _login(client)

    assert _rows(client.get("/prints?sort=material").text) == ["known.gcode", "unknown.gcode"]
    assert _rows(client.get("/prints?sort=-material").text) == ["known.gcode", "unknown.gcode"]


def test_a_nonsense_sort_key_falls_back_to_the_default(client, config):
    """It arrives from a query string; a stale bookmark should show the
    archive rather than a 500."""
    conn = _conn(config)
    _job(conn, "/archive/vase.gcode", "VaseV914.stl")
    _login(client)

    page = client.get("/prints?sort=; DROP TABLE print_jobs")

    assert page.status_code == 200
    assert "Sliced ↓" in page.text
    assert _print_job_count(_conn(config)) == 1


# --- endless scrolling --------------------------------------------------


def _many(conn, count, **fields):
    for index in range(count):
        _job(conn, f"/archive/job{index:03d}.gcode", f"M{index}.stl", **fields)


def test_the_table_ends_in_a_sentinel_that_fetches_the_next_chunk(client, config):
    conn = _conn(config)
    _many(conn, 61)
    _login(client)

    page = client.get("/prints").text

    assert page.count('<a href="/prints/') == 60, "one chunk, not the whole archive"
    assert 'hx-trigger="revealed"' in page
    assert 'hx-get="/prints?page=2&amp;chunk=1"' in page
    assert 'href="/prints?page=2"' in page, "and a plain link for a browser with no JS"


def test_the_chunk_is_rows_and_nothing_else(client, config):
    """htmx swaps it in place of the sentinel that asked, so it has to
    land inside the table body - a whole page would put a <html> in
    there."""
    conn = _conn(config)
    _many(conn, 61)
    _login(client)

    chunk = client.get("/prints?page=2&chunk=1").text

    assert "<html" not in chunk and "<table" not in chunk
    assert chunk.strip().startswith("<tr") or chunk.lstrip().startswith("<tr")
    assert chunk.count('<a href="/prints/') == 1


def test_the_last_chunk_has_no_sentinel(client, config):
    conn = _conn(config)
    _many(conn, 61)
    _login(client)

    assert "hx-trigger" not in client.get("/prints?page=2&chunk=1").text


def test_the_sentinel_carries_the_filters_and_the_order(client, config):
    """Otherwise the second chunk is a different query from the first,
    and the table quietly fills with rows the filter excluded."""
    conn = _conn(config)
    _many(conn, 61, filament_type="PETG")
    _login(client)

    page = client.get("/prints?q=job&filament=PETG&sort=name").text

    assert "q=job" in page and "filament=PETG" in page and "sort=name" in page
    sentinel = re.search(r'hx-get="(/prints[^"]+)"', page).group(1)
    assert "q=job" in sentinel and "filament=PETG" in sentinel and "sort=name" in sentinel
    assert "page=2" in sentinel and "chunk=1" in sentinel


# --- the columns --------------------------------------------------------


def test_material_and_weight_are_two_columns(client, config):
    conn = _conn(config)
    _job(conn, "/archive/vase.gcode", "VaseV914.stl", filament_type="PETG", material_g=101.5)
    _login(client)

    page = client.get("/prints").text

    headers = re.findall(r"<th class=\"sortable[^>]*>\s*<a[^>]*>([^<↑↓]+)", page)
    assert [header.strip() for header in headers] == ["Job", "Printer", "Time", "Material", "Weight", "Sliced"]
    assert "<td>PETG</td>" in page
    assert "102 g" in page


def test_the_sliced_column_is_a_date_and_not_a_moment(client, config):
    """A list of hundreds of rows does not want the second a plate was
    sliced, and the server-rendered text is trimmed the same way the
    browser trims it - so no-JS sees a date too."""
    conn = _conn(config)
    _job(conn, "/archive/vase.gcode", "VaseV914.stl")
    _login(client)

    page = client.get("/prints").text

    assert '<time datetime="2026-09-07T00:00:00+00:00" data-date' in page
    assert ">2026-09-07</time>" in page
    assert "2026-09-07T00:00:00+00:00</time>" not in page


def test_a_filter_that_matches_nothing_still_shows_the_boxes(client, config):
    """The boxes are gated on the archive holding anything, not on the
    filter leaving anything - they are how a person undoes the filter
    that emptied the table."""
    conn = _conn(config)
    _job(conn, "/archive/vase.gcode", "VaseV914.stl")
    _login(client)

    page = client.get("/prints?q=nothing-is-called-this").text

    assert "0 matching" in page
    assert 'class="print-filters"' in page and ">Reset</a>" in page


def test_the_sorted_column_says_so_to_a_screen_reader(client, config):
    conn = _conn(config)
    _job(conn, "/archive/vase.gcode", "VaseV914.stl")
    _login(client)

    assert 'aria-sort="descending"' in client.get("/prints").text
    assert 'aria-sort="ascending"' in client.get("/prints?sort=name").text


# --- run history (architecture.md, "Print runs") ------------------


def _run(conn, printer_id, print_job_id, job_id, started_at, status="completed", seconds=3147.0):
    library_db.write_print_runs(
        conn,
        printer_id,
        [
            library_db.PrintRun(
                moonraker_job_id=job_id,
                started_at=started_at,
                remote_path="Vases/rose.gcode",
                status=status,
                ended_at=None,
                print_seconds=seconds,
                filament_mm=12834.2,
                metadata_json=None,
            )
        ],
    )
    with conn:
        conn.execute(
            "UPDATE print_runs SET print_job_id = ?, link_state = 'unique' WHERE moonraker_job_id = ?",
            (print_job_id, job_id),
        )


def test_a_print_page_lists_every_run_newest_first_a_retired_printers_included(client, config):
    """Retiring a printer takes nothing from what it printed."""
    conn = _conn(config)
    job_id = _job(conn, "/archive/Prints/FDM/Vases/rose.gcode")
    core = library_db.add_printer(conn, "VCore 3 500", "fdm")
    sold = library_db.add_printer(conn, "Old Minion", "fdm")
    library_db.set_printer_status(conn, sold, library_db.RETIRED)
    _run(conn, sold, job_id, "000007", "2024-02-02T07:44:00+00:00", status="cancelled", seconds=42.0)
    _run(conn, core, job_id, "0001D8", "2026-09-10T12:15:18+00:00", status="klippy_shutdown")
    _login(client)

    page = client.get(f"/prints/{job_id}").text

    runs = page[page.index("<h3>Runs</h3>") :]
    assert "2 times a printer recorded running this file" in runs
    assert runs.index("VCore 3 500") < runs.index("Old Minion")
    assert "Klipper shut down" in runs and "canceled" in runs
    assert "12.8 m" in runs


def test_the_outcome_is_the_printer_s_word_never_a_verdict(client, config):
    """`completed` means the file reached its last line. The page says so,
    and never calls a run a success."""
    conn = _conn(config)
    job_id = _job(conn, "/archive/Prints/FDM/Vases/rose.gcode")
    printer = library_db.add_printer(conn, "VCore 3 500", "fdm")
    _run(conn, printer, job_id, "000001", "2026-09-10T12:15:18+00:00")
    _run(conn, printer, job_id, "000002", "2026-09-11T08:00:00+00:00", status="in_progress")
    _login(client)

    runs = client.get(f"/prints/{job_id}").text.split("<h3>Runs</h3>")[1]

    assert "not whether the part came out" in runs
    assert "no end recorded" in runs
    assert "success" not in runs.lower()


def test_a_file_no_printer_ran_has_no_runs_section(client, config):
    """Not "never printed": a printer's history only reaches back so far,
    so the absence of a run is not evidence of anything."""
    conn = _conn(config)
    job_id = _job(conn, "/archive/Prints/FDM/Vases/rose.gcode")
    _login(client)

    assert "<h3>Runs</h3>" not in client.get(f"/prints/{job_id}").text


def _as_viewer(client, conn):
    csrf = _csrf(client.get("/prints").text)
    viewer_id = library_db.add_user(conn, "family", role="viewer")
    library_db.set_user_password_hash(conn, viewer_id, hash_password("familypass123"))
    client.post("/logout", data={"csrf_token": csrf}, follow_redirects=False)
    client.cookies.delete("omnichest_session")
    _login(client, display_name="family", password="familypass123")


def test_a_viewer_is_not_told_the_name_of_a_hidden_pack_on_the_plate(client, config):
    """library_db.visible_to_viewers_sql: "a hidden pack reachable by typing
    its id is not hidden". The plate table used plain get_pack, so a viewer
    saw the name of a pack an admin had hidden. Both link states are
    covered - a confirmed link would otherwise fall through to "you said it
    is not in the library", which is false."""
    conn = _conn(config)
    pack_id = _pack(conn, config, "Secret Pack", ["VaseV914.stl", "Base.stl"])
    job_id = _job(conn, "/archive/Prints/FDM/rose.gcode", "VaseV914.stl", "Base.stl")
    derived, confirmed = library_db.list_print_job_objects(conn, job_id)
    library_db.set_print_job_object_link(conn, derived["id"], model_id=None, pack_id=pack_id, link_state="unique")
    library_db.set_print_job_object_link(
        conn, confirmed["id"], model_id=None, pack_id=pack_id, link_state="unique", confirmed=True
    )
    library_db.set_pack_hidden(conn, [pack_id], hidden=True)
    _login(client)
    assert "Secret Pack" in client.get(f"/prints/{job_id}").text, "an admin still sees it"

    _as_viewer(client, conn)
    page = client.get(f"/prints/{job_id}").text

    assert "Secret Pack" not in page
    assert f"/packs/{pack_id}" not in page
    assert "you said it is not in the library" not in page
    assert page.count("no model has this name") == 2


# --- the file itself ---------------------------------------------------


def _file(config, conn, *inside, content=b"G28\nG1 X10\n"):
    """A sliced file in the library, with its print."""
    path = config.stl_out_path.joinpath(*inside)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path, _job(conn, str(path))


def test_a_print_is_downloaded_as_it_is_on_the_disk(client, config):
    conn = _conn(config)
    _login(client)
    _, job_id = _file(config, conn, "Vases", "róse vase.gcode", content=b"G28\n\x00\xff")
    address = f"/prints/{job_id}/download"
    assert f'href="{address}">Download</a>' in client.get(f"/prints/{job_id}").text

    answer = client.get(address)

    assert (answer.status_code, answer.content) == (200, b"G28\n\x00\xff")
    assert answer.headers["content-disposition"] == "attachment; filename*=utf-8''r%C3%B3se%20vase.gcode"
    # Never as text or as a page: a browser saves the file and draws nothing.
    assert answer.headers["content-type"] == "application/octet-stream"
    assert client.get(f"/prints/{job_id + 1}/download").status_code == 404


def test_the_list_downloads_each_print_too(client, config):
    conn = _conn(config)
    _login(client)
    jobs = [_file(config, conn, "Vases", name)[1] for name in ("rose.gcode", 'tall "one".gcode')]
    page = client.get("/prints").text

    rows = page.split("<tbody>")[1].split("<tr>")[1:]
    assert len(rows) == 2
    for job, name in zip(jobs, ("rose.gcode", "tall &#34;one&#34;.gcode"), strict=True):
        [row] = [row for row in rows if f'href="/prints/{job}/download"' in row]
        # Between the picture and the name.
        assert row.index("thumb-cell") < row.index(f'aria-label="Download {name}"') < row.index("path-cell")
    assert client.get(f"/prints/{jobs[0]}/download").status_code == 200
    # As many headings as cells, or every heading stands over the wrong column.
    assert page.split("<thead>")[1].split("</thead>")[0].count("<th") == rows[0].count("<td")


def test_every_account_downloads_a_print_and_nobody_else_does(client, config):
    conn = _conn(config)
    _login(client)
    _, job_id = _file(config, conn, "Vases", "rose.gcode")
    _as_viewer(client, conn)
    assert client.get(f"/prints/{job_id}/download").status_code == 200

    client.cookies.clear()
    answer = client.get(f"/prints/{job_id}/download", follow_redirects=False)
    assert answer.status_code == 303 and answer.headers["location"].startswith("/login")


def test_a_print_in_a_hidden_pack_is_not_downloaded_by_a_viewer(client, config):
    """The pack's own page answers a viewer that there is no such pack."""
    conn = _conn(config)
    pack_id = _pack(conn, config, "Secret Pack", ["vase.stl"])
    _, job_id = _file(config, conn, "_UNSORTED", "Secret Pack", "Sliced", "vase.gcode")
    library_db.set_pack_hidden(conn, [pack_id], hidden=True)
    conn.commit()
    _login(client)
    address = f"/prints/{job_id}/download"
    assert client.get(address).status_code == 200, "an admin still sees the pack"

    _as_viewer(client, conn)

    assert client.get(address).status_code == 404


def test_a_print_whose_file_is_out_of_reach_says_why(client, config, tmp_path):
    conn = _conn(config)
    _login(client)
    page = {"accept": "text/html"}

    def said(job_id):
        answer = client.get(f"/prints/{job_id}/download", headers=page)
        assert answer.status_code == 404
        return answer.text

    path, missing = _file(config, conn, "Vases", "rose.gcode")
    path.unlink()
    assert "file is missing on the server, so there is nothing to download." in said(missing)

    outside = tmp_path / "secret.txt"
    outside.write_text("not a print")
    (config.stl_out_path / "link.gcode").symlink_to(outside)
    assert "file is not inside its folder on the server." in said(_job(conn, str(config.stl_out_path / "link.gcode")))
    assert "file is in no library and no print folder." in said(_job(conn, str(outside)))

    _, waiting = _file(config, conn, "Vases", "tulip.gcode")
    conn.execute("UPDATE library_folders SET set_aside_at = '2026-01-01'")
    conn.commit()
    assert "is set aside, so there is nothing to download." in said(waiting)


# --- prints in the folder of a hidden pack -----------------------------


def _hidden_and_shown(client, config, conn, hide):
    """One print in the folder of "Secret Pack", one in "Secret Pack 2" beside it,
    which begins with the same name, each with a model of the shown pack on its
    plate, and the first pack hidden by `hide`."""
    secret = _pack(conn, config, "Secret Pack", ["vase.stl"])
    shown = _pack(conn, config, "Secret Pack 2", ["bowl.stl"])
    model = conn.execute("SELECT id FROM models WHERE pack_id = ?", (shown,)).fetchone()["id"]
    jobs = []
    for pack, name, filament in (("Secret Pack", "quiet", "PETG"), ("Secret Pack 2", "loud", "PLA")):
        path = config.stl_out_path / "_UNSORTED" / pack / "Sliced" / f"{name}.gcode"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"G28\n")
        job = _job(conn, str(path), "bowl.stl", filament_type=filament, print_seconds=3600)
        [on_plate] = library_db.list_print_job_objects(conn, job)
        library_db.set_print_job_object_link(conn, on_plate["id"], model_id=model, pack_id=shown, link_state="unique")
        library_db.record_print_job_preview(conn, job, b"webp")
        jobs.append(job)
    hide(conn, secret)
    conn.commit()
    _login(client)
    return jobs, shown


def _by_its_own_mark(conn, pack_id):
    library_db.set_pack_hidden(conn, [pack_id], hidden=True)


def _by_its_category(conn, pack_id):
    conn.execute("UPDATE packs SET category = 'Private' WHERE id = ?", (pack_id,))
    conn.execute("INSERT INTO hidden_categories (name, hidden_at) VALUES ('Private', '2026-12-31')")


def _addresses(job):
    return [f"/prints/{job}", f"/print-previews/{job}", f"/prints/{job}/download"]


@pytest.mark.parametrize("hide", [_by_its_own_mark, _by_its_category])
def test_a_viewer_finds_no_print_of_a_hidden_pack(client, config, hide):
    conn = _conn(config)
    (secret, loud), _shown = _hidden_and_shown(client, config, conn, hide)
    page = client.get("/prints").text
    assert "quiet.gcode" in page and "loud.gcode" in page, "an admin sees both"
    assert {client.get(address).status_code for address in _addresses(secret)} == {200}

    _as_viewer(client, conn)
    page = client.get("/prints").text

    assert "loud.gcode" in page
    # Neither its row, nor its place in the counts and in the filter boxes.
    assert "quiet" not in page and "PETG" not in page
    assert "1 job read from your print archive" in page
    assert "0 matching." in client.get("/prints?q=quiet").text
    assert {client.get(address).status_code for address in _addresses(secret)} == {404}
    assert {client.get(address).status_code for address in _addresses(loud)} == {200}
    csrf = _csrf(page)
    assert client.post(f"/prints/{secret}/open-folder", data={"csrf_token": csrf}).status_code == 404


def test_a_model_s_count_of_prints_is_what_the_prints_page_lists(client, config):
    """The count is a link to the Prints page, which would list fewer."""
    conn = _conn(config)
    _jobs, shown = _hidden_and_shown(client, config, conn, _by_its_own_mark)
    assert "printed 2&times;" in client.get(f"/packs/{shown}").text

    _as_viewer(client, conn)

    assert "printed 1&times;" in client.get(f"/packs/{shown}").text


def test_a_printer_s_own_record_keeps_a_hidden_pack_s_print_without_its_file(client, config):
    """The printer ran it, and its counts say so; the file is what is hidden."""
    conn = _conn(config)
    (secret, loud), _shown = _hidden_and_shown(client, config, conn, _by_its_own_mark)
    printer = library_db.add_printer(conn, "RatRig", "fdm")
    for number, job in enumerate((secret, loud)):
        conn.execute(
            "INSERT INTO print_runs (printer_id, moonraker_job_id, remote_path, status, started_at, print_seconds, "
            "print_job_id, link_state) VALUES (?, ?, ?, 'completed', ?, 60, ?, 'unique')",
            (printer, f"00000{number}", f"plates/{number}.gcode", f"2026-12-0{number + 1}T10:00:00+00:00", job),
        )
    conn.commit()
    page = client.get(f"/printers/{printer}").text
    assert f'href="/prints/{secret}"' in page and "Secret Pack/Sliced" in page

    _as_viewer(client, conn)
    page = client.get(f"/printers/{printer}").text

    assert f'href="/prints/{loud}"' in page
    assert f"/prints/{secret}" not in page and "quiet" not in page and "Secret Pack/Sliced" not in page
    assert "0.gcode" in page, "under the name the printer has for it"
