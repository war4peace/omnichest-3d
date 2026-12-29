"""Admin → Settings: the share of memory one render may use, and the
settings beside it (omnichest3d/settings.py,
webui/routes_admin_settings.py, architecture.md "Settings").

The rules it follows: the value saved on the page wins over its
environment variable, which only supplies the value the page starts from;
the limit is a percentage of the machine's memory, 75% unless changed;
and a change applies the next time the thing runs - no restart."""

import dataclasses
import re

import pytest
from fastapi.testclient import TestClient

from omnichest3d import config as config_mod
from omnichest3d import library_db, settings
from omnichest3d.config import Config
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
from tests.said import said_by, visit

#: What the machine says it has, for every test: the numbers on the page
#: and the limit follow it, and the real box's figure would make them move.
MEMORY_GB = 10.0


@pytest.fixture(autouse=True)
def ten_gigabytes(monkeypatch):
    monkeypatch.setattr(config_mod, "_usable_memory_gb", lambda: MEMORY_GB)
    monkeypatch.setattr(config_mod, "_memory_free_gb", lambda: MEMORY_GB)
    for setting in settings.SETTINGS:
        if setting.env:
            monkeypatch.delenv(setting.env, raising=False)


@pytest.fixture
def config(tmp_path):
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
        render_after_run=False,
    )


@pytest.fixture
def conn(config):
    config.config_path.mkdir(parents=True, exist_ok=True)
    c = library_db.connect(config.config_path)
    library_db.initialize_schema(c)
    yield c
    c.close()


# --- where a value comes from ------------------------------------------------


def test_the_default_is_three_quarters_of_memory(config, conn):
    rm = settings.current(settings.RENDER_MEMORY_PERCENT, config, conn)

    assert (rm.value, rm.source) == (75.0, settings.SOURCE_DEFAULT)
    assert config_mod.render_budget_bytes(rm.value) == 7_500_000_000


def test_the_environment_only_supplies_the_starting_value(config, conn, monkeypatch):
    monkeypatch.setenv(settings.RENDER_MEMORY_PERCENT.env, "60")
    started = dataclasses.replace(config, render_memory_percent=60.0)
    assert settings.current(settings.RENDER_MEMORY_PERCENT, started, conn).source == settings.SOURCE_ENVIRONMENT

    settings.save(conn, settings.RENDER_MEMORY_PERCENT, "90", user_id=None)

    # The page wins, and goes on winning while the variable says 60.
    rm = settings.current(settings.RENDER_MEMORY_PERCENT, started, conn)
    assert (rm.value, rm.source, rm.starting) == (90.0, settings.SOURCE_SAVED, 60.0)


def test_a_setting_turned_off_keeps_the_number_it_had(config, conn):
    memory = settings.RENDER_MEMORY_PERCENT
    assert settings.value_when_on(memory, config, conn) == 75.0
    # Off by its variable, it has no number of its own but the default.
    assert settings.value_when_on(memory, dataclasses.replace(config, render_memory_percent=0.0), conn) == 75.0
    # Off on the page with nothing saved before: the variable's.
    settings.save(conn, memory, "0", user_id=None)
    assert settings.value_when_on(memory, dataclasses.replace(config, render_memory_percent=60.0), conn) == 60.0

    for typed in ("90", "0", "0"):
        settings.save(conn, memory, typed, user_id=None)

    assert settings.current(memory, config, conn).value == 0
    assert settings.value_when_on(memory, config, conn) == 90.0


@pytest.mark.parametrize("setting", [s for s in settings.SETTINGS if s.off is not None], ids=lambda s: s.key)
def test_a_setting_that_can_be_off_has_a_number_to_come_back_to(setting):
    assert setting.default not in (None, setting.off)
    assert setting.parse(setting.text(setting.off)) == setting.off


def test_a_config_with_nothing_saved_is_left_exactly_as_it_was(config, conn):
    """How every hand-built Config - every test's - keeps its limits."""
    explicit = dataclasses.replace(config, max_model_bytes=123)

    assert settings.apply(explicit, conn) is explicit


def test_a_saved_share_becomes_the_model_size_limit(config, conn):
    settings.save(conn, settings.RENDER_MEMORY_PERCENT, "50", user_id=None)

    applied = settings.apply(config, conn)
    measured = settings.apply(dataclasses.replace(config, measure_memory=True), conn)

    # 50% of 10 GB is 5 GB for one render; a model needs 6x its
    # binary-STL size. The server's Config measures it when asked; a
    # hand-built one has it fixed.
    assert applied.max_model_bytes == applied.model_limit() == int(5e9 / 6.0)
    assert (measured.max_model_bytes, measured.model_limit()) == (0, int(5e9 / 6.0))


def test_zero_means_no_limit(config, conn):
    settings.save(conn, settings.RENDER_MEMORY_PERCENT, "0", user_id=None)

    assert settings.apply(config, conn).max_model_bytes == 0


@pytest.mark.parametrize("typed", ["abc", "-5", "0.5", "101", "nan", ""])
def test_a_share_that_is_not_one_is_refused(conn, typed):
    with pytest.raises(settings.SettingRefused, match="from 1 to 100"):
        settings.save(conn, settings.RENDER_MEMORY_PERCENT, typed, user_id=None)
    assert library_db.get_setting(conn, settings.RENDER_MEMORY_PERCENT.key) is None


def test_a_percent_sign_is_fine(conn):
    assert settings.save(conn, settings.RENDER_MEMORY_PERCENT, " 80 % ", user_id=None) == 80.0


# --- the backfill honours it, with no restart ---------------------------------


def test_the_next_backfill_uses_the_saved_share(config, conn, tmp_path):
    """The Config the server built at startup never changes; the share
    saved on the page is read when the backfill starts."""
    from tests.unit.test_thumbnailing import _make_dest, _record_pack, _sized, _write_cube_stl

    from omnichest3d.execution.thumbnailing import generate_missing_thumbnails

    dest = _make_dest(tmp_path, "pack")
    _write_cube_stl(dest / "big.stl")
    _record_pack(conn, dest, "pack")
    _sized(conn, "big.stl", 4 * 10**9)  # needs 6.2 GB: fits in 75% of 10 GB, not in 50%
    conn.commit()
    started = dataclasses.replace(config, measure_memory=True)  # as the server builds it
    settings.save(conn, settings.RENDER_MEMORY_PERCENT, "50", user_id=None)

    result = generate_missing_thumbnails(started)

    assert result.skipped_by_reason == {"too_large": 1}
    detail = conn.execute("SELECT detail FROM thumbnail_failures").fetchone()[0]
    assert "over the 5.00 GB one render may use here (50% of this machine's memory)" in detail


# --- the page --------------------------------------------------------------


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        yield c


def _csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def _login_admin(client):
    r = client.get("/setup")
    client.post(
        "/setup",
        data={"display_name": "owner", "password": "testpass123", "confirm_password": "testpass123",
              "csrf_token": _csrf(r.text)},
        follow_redirects=False,
    )


def _post(client, slug="render-memory", **data):
    token = _csrf(client.get("/admin/settings").text)
    return client.post(f"/admin/settings/{slug}", data={"csrf_token": token, **data},
                       headers={"HX-Request": "true"})


def test_the_page_shows_the_share_and_keeps_its_texts_behind_an_i(client):
    _login_admin(client)

    page = client.get("/admin/settings").text

    assert '<a href="/admin/settings" class="is-here">Settings</a>' in page
    assert 'id="setting-render-memory-value" name="value" value="75"' in page
    # Each text behind an (i).
    for name, text in (
        ("settings-help", "Changes are saved automatically. A restart is not required."),
        ("setting-render-memory-help", "The percentage is of free RAM."),
        ("setting-render-after-run-help", "A checked box renders thumbnails automatically, in a separate process,"),
    ):
        assert f'<span class="help-text" id="{name}" role="tooltip">{text}' in page
    row = page.split('id="setting-render-memory"')[1].split('<div class="setting" ')[0]
    assert "Maximum rendering RAM usage (%):" in row
    assert row.count("The percentage is of free RAM.") == 1
    # What it comes to changes with the server's memory, so no figure is given.
    assert " GB" not in row and "This is the default." not in row


def test_a_saved_share_answers_with_its_row_and_nothing_about_the_change(client, config):
    _login_admin(client)

    row = _post(client, value="80")

    assert row.text.startswith('<div class="setting" id="setting-render-memory">')
    assert 'value="80"' in row.text
    # No "Changed ... by ... Go back to".
    assert "setting-source" not in row.text and "Changed" not in row.text and "Go back" not in row.text


def test_a_refused_share_keeps_what_was_typed_and_saves_nothing(client, config):
    _login_admin(client)

    row = _post(client, value="150")

    assert "Type a number from 1 to 100." in row.text
    assert 'value="150"' in row.text and 'aria-invalid="true"' in row.text
    conn = library_db.connect(config.config_path)
    assert library_db.get_setting(conn, settings.RENDER_MEMORY_PERCENT.key) is None
    conn.close()


def _box(html: str, slug: str) -> tuple[bool, str, bool]:
    """A row that can be off: whether it is ticked, the number in its box,
    and whether the box is greyed."""
    tick = re.search(rf'<input type="checkbox" id="setting-{slug}-on"[^>]*>', html).group(0)
    number = re.search(rf'<input type="text" id="setting-{slug}-value"[^>]*>', html).group(0)
    return " checked" in tick, re.search(r' value="([^"]*)"', number).group(1), " disabled" in number


@pytest.mark.parametrize(("slug", "typed", "off"), [
    ("render-memory", "80", "0"), ("download-wait", "5", "0"), ("daily-backup-hour", "06:00", "off"),
])
def test_unticking_turns_a_setting_off_and_ticking_brings_its_number_back(client, config, slug, typed, off):
    """A tick box before the text, in place of a number that means off."""
    def saved():
        conn = library_db.connect(config.config_path)
        try:
            return library_db.get_setting(conn, f"{_key(slug)}")["value"]
        finally:
            conn.close()

    _login_admin(client)
    row = _post(client, slug=slug, ticked=["off", "on"], value=typed)
    assert _box(row.text, slug) == (True, typed, False)

    # What the box still held as it was unticked is not looked at.
    row = _post(client, slug=slug, ticked="off", value="nonsense")
    assert _box(row.text, slug) == (False, typed, True) and saved() == off

    # A greyed box posts nothing.
    row = _post(client, slug=slug, ticked=["off", "on"])
    assert _box(row.text, slug) == (True, typed, False) and saved() == typed


@pytest.mark.parametrize(("slug", "most"), [("render-memory", 100), ("download-wait", 60)])
@pytest.mark.parametrize("typed", ["0", "0.5"])
def test_a_number_below_1_is_refused_and_only_the_check_box_turns_it_off(client, slug, most, typed):
    _login_admin(client)
    _post(client, slug=slug, ticked=["off", "on"], value="5")

    row = _post(client, slug=slug, ticked=["off", "on"], value=typed)

    assert _box(row.text, slug) == (True, typed, False)
    assert f"Type a number from 1 to {most}." in row.text
    assert _box(client.get("/admin/settings").text, slug) == (True, "5", False)


def _key(slug: str) -> str:
    from omnichest3d.webui.routes_admin_settings import _BY_SLUG

    return _BY_SLUG[slug].setting.key


def test_a_refused_number_stays_ticked(client):
    _login_admin(client)

    row = _post(client, slug="download-wait", ticked=["off", "on"], value="soon")

    assert _box(row.text, "download-wait") == (True, "soon", False)
    assert "Type a number from 1 to 60." in row.text


def test_a_value_from_a_variable_names_it_until_one_is_saved(client, monkeypatch):
    monkeypatch.setenv(settings.RENDER_MEMORY_PERCENT.env, "75")
    _login_admin(client)

    assert "Set by <code>OMNICHEST_RENDER_MEMORY_PERCENT</code>" in client.get("/admin/settings").text
    assert "Set by" not in _post(client, value="80").text


def test_without_javascript_the_form_still_saves(client, config):
    _login_admin(client)
    token = _csrf(client.get("/admin/settings").text)

    r = client.post("/admin/settings/render-memory", data={"csrf_token": token, "value": "60"},
                    follow_redirects=False)

    assert (r.status_code, r.headers["location"]) == (303, "/admin/settings")
    assert 'value="60"' in client.get("/admin/settings").text


def test_a_viewer_cannot_change_a_setting(client, config):
    _login_admin(client)
    conn = library_db.connect(config.config_path)
    user_id = library_db.add_user(conn, "kid", role="viewer")
    library_db.set_user_password_hash(conn, user_id, hash_password("viewerpass123"))
    conn.close()
    client.cookies.delete("omnichest_session")
    r = client.get("/login")
    client.post("/login", data={"display_name": "kid", "password": "viewerpass123", "csrf_token": _csrf(r.text)})

    page = client.get("/admin/settings", follow_redirects=False)
    token = _csrf(client.get("/packs").text)
    post = client.post("/admin/settings/render-memory", data={"csrf_token": token, "value": "99"},
                       follow_redirects=False)

    assert page.status_code in (303, 403)
    assert post.status_code in (303, 403)
    conn = library_db.connect(config.config_path)
    assert library_db.get_setting(conn, settings.RENDER_MEMORY_PERCENT.key) is None
    conn.close()


def test_a_change_needs_the_csrf_token(client, config):
    _login_admin(client)

    r = client.post("/admin/settings/render-memory", data={"value": "99"})

    assert r.status_code == 403


def test_without_javascript_a_refusal_comes_back_under_its_own_box(client):
    _login_admin(client)
    token = _csrf(client.get("/admin/settings").text)

    r = client.post("/admin/settings/render-memory", data={"csrf_token": token, "value": "150"})

    assert r.url.path == "/admin/settings"
    row = r.text.split('id="setting-render-memory"')[1].split('<div class="setting" ')[0]
    assert "Type a number from 1 to 100." in row and 'value="150"' in row


def test_an_unknown_setting_is_not_found(client):
    _login_admin(client)

    assert _post(client, slug="no-such-thing", value="1").status_code == 404


# --- render thumbnails after a run ---------------------------------------------


def test_the_switch_is_a_checkbox_that_starts_from_the_config(client):
    """The fixture's Config says off, as a test's hand-built one would."""
    _login_admin(client)

    page = client.get("/admin/settings").text

    box = re.search(r'<input type="checkbox" id="setting-render-after-run-value"[^>]*>', page).group(0)
    assert re.search(r"\schecked\b", box) is None
    # A tick box says for itself that it is at its default.
    row = page.split('id="setting-render-after-run"')[1].split('<div class="setting" ')[0]
    assert "setting-source" not in row and "setting-effect" not in row


def test_ticking_the_switch_saves_on_and_unticking_saves_off(client, config):
    _login_admin(client)

    # A ticked box posts the hidden "off" and then its own "on"; the last one wins.
    on = _post(client, slug="render-after-run", value=["off", "on"])
    assert re.search(r'id="setting-render-after-run-value"[^>]*\schecked\s', on.text)

    off = _post(client, slug="render-after-run", value="off")
    assert not re.search(r'id="setting-render-after-run-value"[^>]*\schecked\s', off.text)
    conn = library_db.connect(config.config_path)
    assert settings.apply(config, conn).render_after_run is False
    assert library_db.get_setting(conn, "render_after_run")["value"] == "off"
    conn.close()


def test_a_saved_switch_wins_over_the_variable(config, conn, monkeypatch):
    monkeypatch.setenv(settings.RENDER_AFTER_RUN.env, "1")
    started = dataclasses.replace(config, render_after_run=True)

    settings.save(conn, settings.RENDER_AFTER_RUN, "off", user_id=None)

    assert settings.apply(started, conn).render_after_run is False


@pytest.mark.parametrize("typed", ["maybe", "", "2"])
def test_a_switch_is_either_on_or_off(conn, typed):
    with pytest.raises(settings.SettingRefused, match="either on or off"):
        settings.save(conn, settings.RENDER_AFTER_RUN, typed, user_id=None)


def test_a_job_with_no_connection_of_its_own_reads_the_saved_value(config, conn):
    settings.save(conn, settings.RENDER_AFTER_RUN, "on", user_id=None)

    assert settings.applied(config).render_after_run is True


# --- the large-model size, retired --------------------------------------------


def test_a_large_model_size_saved_before_it_went_is_ignored(client, config, conn):
    """Every model takes its turn, so the *Large model* setting went. A
    size an installation saved for it stays in its row, read by nothing,
    and the page no longer offers it."""
    library_db.set_setting(conn, "large_model_bytes", "0.5", user_id=None)

    assert settings.apply(config, conn) == config
    assert not hasattr(config, "large_model_bytes")
    _login_admin(client)
    page = client.get("/admin/settings").text
    assert "setting-large-model" not in page and "Large model" not in page


# --- the unfinished-download wait ----------------------------------------------


@pytest.mark.parametrize(("typed", "seconds"), [("5", 5.0), ("0", 0.0), ("2.5 s", 2.5), ("60", 60.0)])
def test_a_wait_is_typed_in_seconds(conn, typed, seconds):
    assert settings.save(conn, settings.DOWNLOAD_PROBE_SECONDS, typed, user_id=None) == seconds


@pytest.mark.parametrize("typed", ["61", "-1", "0.5", "soon", ""])
def test_a_wait_is_at_most_a_minute(conn, typed):
    with pytest.raises(settings.SettingRefused, match="Type a number from 1 to 60."):
        settings.save(conn, settings.DOWNLOAD_PROBE_SECONDS, typed, user_id=None)


def test_the_next_pre_check_waits_as_long_as_the_page_says(config, conn, monkeypatch):
    from omnichest3d.planning import dryrun

    for d in (config.stl_dl_path, config.stl_tmp_path, config.stl_out_path):
        d.mkdir(parents=True, exist_ok=True)
    waited = []
    monkeypatch.setattr(dryrun, "_probe_for_growth", lambda plans, seconds: waited.append(seconds))
    settings.save(conn, settings.DOWNLOAD_PROBE_SECONDS, "12", user_id=None)

    dryrun.run_dry_run(config)

    assert waited == [12.0]


def test_the_wait_row_keeps_its_text_behind_an_i(client):
    _login_admin(client)

    row = _post(client, slug="download-wait", value="5").text

    assert "Monitor an unfinished download (seconds):" in row
    assert row.count("labels it “Still downloading” or “Incomplete download”. Either way, it is skipped.") == 1
    assert "setting-effect" not in row and "setting-source" not in row


# --- a pack's video or its picture ---------------------------------------------


def test_the_cover_switch_is_set_on_the_page_only(config, conn, monkeypatch):
    """No variable, so not in Config: it starts from its default and is
    read from the database."""
    assert settings.PREFER_VIDEO_COVER.env is None
    assert not hasattr(config, settings.PREFER_VIDEO_COVER.key)
    assert settings.saved_or_default(conn, settings.PREFER_VIDEO_COVER) is True
    assert settings.current(settings.PREFER_VIDEO_COVER, config, conn).source == settings.SOURCE_DEFAULT

    settings.save(conn, settings.PREFER_VIDEO_COVER, "off", user_id=None)

    assert settings.saved_or_default(conn, settings.PREFER_VIDEO_COVER) is False
    assert settings.apply(config, conn) is config


def test_the_cover_row_has_its_words_behind_an_i(client):
    _login_admin(client)

    page = client.get("/admin/settings").text
    assert re.search(r'id="setting-video-cover-value"[^>]*\schecked\s', page)
    assert "Prefer video covers" in page

    row = _post(client, slug="video-cover", value="off").text
    assert not re.search(r'id="setting-video-cover-value"[^>]*\schecked\s', row)
    assert row.count("Qualifying existing packs get a video cover during the next library refresh.") == 1
    assert "setting-effect" not in row and "setting-source" not in row


# --- the database copies kept ---


def _copies(config, count):
    from tests.unit.test_appdata import _database

    for days in range(count):
        _database(config.config_path / "backups" / f"pre-change-{days}.db", mtime_days=days, size=1_000_000)


def test_the_copies_row_says_when_the_disk_is_short_of_room_and_nothing_otherwise(client, config, monkeypatch):
    from tests.unit.test_appdata import _disk
    from omnichest3d import appdata

    _login_admin(client)
    _copies(config, 2)
    _disk(monkeypatch, 28.4)

    # On Admin -> Database since its copies have a page.
    page = client.get("/admin/database").text

    assert "<h3>Backups</h3>" in page
    assert 'id="setting-database-copies-value" name="value" value="3"' in page
    assert "setting-database-copies-effect" not in page and "28.4 GB is free" not in page
    assert "immediately if you lower the number" in page

    monkeypatch.setattr(appdata, "DATA_FLOOR_MIN_BYTES", 2 * 10**9)
    _disk(monkeypatch, 1.2)
    page = client.get("/admin/database").text
    assert "Only 1.2 GB is free where the database lives, and a job needs 2.0 GB there to start" in page


def test_lowering_the_copies_kept_removes_the_older_ones_at_once(client, config):
    _login_admin(client)
    _copies(config, 5)

    row = _post(client, slug="database-copies", value="2")

    assert 'name="value" value="2"' in row.text
    assert sorted(p.name for p in (config.config_path / "backups").iterdir()) == ["pre-change-0.db", "pre-change-1.db"]
    # Raised again, it keeps what is there: nothing comes back.
    row = _post(client, slug="database-copies", value="3")
    assert 'name="value" value="3"' in row.text
    assert len(list((config.config_path / "backups").iterdir())) == 2


def test_lowering_the_copies_kept_keeps_a_copy_made_by_hand(client, config):
    """Only the daily copies count, and the row says so."""
    from tests.unit.test_appdata import _database

    _login_admin(client)
    _copies(config, 3)
    _database(config.config_path / "backups" / "before-restore.db", mtime_days=9, made_by="before-restore")

    row = _post(client, slug="database-copies", value="1")

    assert "Backups made any other way are kept until you delete them." in row.text
    left = sorted(p.name for p in (config.config_path / "backups").iterdir())
    assert left == ["before-restore.db", "pre-change-0.db"]


def test_a_copies_kept_of_none_is_refused_and_removes_nothing(client, config):
    _login_admin(client)
    _copies(config, 4)

    row = _post(client, slug="database-copies", value="0")

    assert "Type a whole number from 1 to 100." in row.text
    assert len(list((config.config_path / "backups").iterdir())) == 4


def test_a_job_pressed_without_room_where_the_database_lives_is_refused_and_says_why(client, config, monkeypatch):
    """The press lands on its page with the reason, not with "already
    running", and nothing starts; the notice goes once there is room."""
    from tests.unit.test_appdata import _disk
    from omnichest3d import appdata

    _login_admin(client)
    monkeypatch.setattr(appdata, "DATA_FLOOR_MIN_BYTES", 2 * 10**9)
    _disk(monkeypatch, 1.2)
    token = _csrf(client.get("/admin/libraries").text)

    # A library's Start thumbnails (the Import page's button went with its
    # panel).
    for back, lands_on in (
        ("", "/admin/libraries?library=1"),
        ("/admin/libraries/add/1", "/admin/libraries/add/1"),
        ("/activity/panel", "/activity/panel"),
    ):
        r = client.post(
            "/admin/libraries/1/thumbnails/start", data={"csrf_token": token, "back": back}, follow_redirects=False
        )
        assert r.status_code == 303 and r.headers["location"] == lands_on and said_by(r) == {"busy": "thumbnails"}
    assert client.app.state.thumbnail_backfill_jobs.current is None
    assert "Only 1.2 GB is free where the database lives" in visit(client, "/activity/panel", busy="thumbnails").text
    page = visit(client, "/admin/libraries", busy="thumbnails").text
    assert (
        '<p class="job-busy" role="status">Only 1.2 GB is free where the database lives, and a job needs '
        "2.0 GB there to start: free some space there first.</p>"
    ) in page
    _disk(monkeypatch, 30)
    assert "job-busy" not in visit(client, "/admin/libraries", busy="thumbnails").text


# --- packs read at once ---


@pytest.mark.parametrize("typed", ["0", "65", "-1", "4.5", "many", ""])
def test_packs_read_at_once_are_from_1_to_64(conn, typed):
    with pytest.raises(settings.SettingRefused, match="Type a whole number from 1 to 64."):
        settings.save(conn, settings.PACKS_AT_ONCE, typed, user_id=None)
    assert settings.saved_or_default(conn, settings.PACKS_AT_ONCE) == 16


def test_the_packs_at_once_row_saves_and_keeps_its_text_behind_an_i(client, config):
    _login_admin(client)
    page = client.get("/admin/settings").text
    assert "Concurrent pack readers:" in page

    row = _post(client, slug="packs-at-once", value="1")

    assert 'value="1"' in row.text and row.text.count("Default: 16. Maximum allowed value: 64") == 1
    assert "setting-effect" not in row.text and "setting-source" not in row.text
    conn = library_db.connect(config.database_path)
    assert settings.saved_or_default(conn, settings.PACKS_AT_ONCE) == 1
    conn.close()
