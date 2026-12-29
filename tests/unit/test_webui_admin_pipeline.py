import dataclasses
import html
import logging
import re
import threading
import time
import zipfile
from collections import namedtuple
from datetime import UTC, datetime
from urllib.parse import quote, urlencode

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution import thumbnailing as thumbnailing_mod
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.planning import freespace as freespace_mod
from omnichest3d.planning import name_overrides, pack_sets
from omnichest3d.planning.dryrun import run_dry_run
from omnichest3d.report.models import UnitOutcome
from omnichest3d.report.render import name_cell_id, pack_set_cell_id
from omnichest3d.webui import import_tabs
from omnichest3d.webui.app import create_app
from omnichest3d.webui.pipeline_jobs import JobState
from omnichest3d.webui.stage_lines import skipped_link
from tests.said import said_by, visit

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


def _print_job_count(conn) -> int:
    """How many print jobs the database holds."""
    return conn.execute("SELECT COUNT(*) FROM print_jobs").fetchone()[0]


@pytest.fixture(autouse=True)
def plenty_of_space(monkeypatch):
    monkeypatch.setattr(freespace_mod.shutil, "disk_usage", lambda _p: _DiskUsage(1024**4, 0, 1024**4))


def _config(tmp_path) -> Config:
    stl_dl = tmp_path / "stl_dl"
    stl_tmp = tmp_path / "stl_tmp"
    stl_out = tmp_path / "stl_out"
    cfg_dir = tmp_path / "config"
    for d in (stl_dl, stl_tmp, stl_out, cfg_dir):
        d.mkdir()
    return Config(
        stl_dl_path=stl_dl,
        stl_tmp_path=stl_tmp,
        stl_out_path=stl_out,
        config_path=cfg_dir,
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


def _make_zip(path, entries: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


def _extract_csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match
    return match.group(1)


def _login_as_admin(client, display_name="owner", password="testpass123"):
    r = client.get("/setup")
    csrf = _extract_csrf(r.text)
    client.post(
        "/setup",
        data={
            "display_name": display_name,
            "password": password,
            "confirm_password": password,
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )


def _trigger(client, action, csrf):
    data = {"csrf_token": csrf}
    if action == "run":
        # The box the confirm page will not submit without. The tests of
        # what happens when it is missing post directly.
        data["downloads_finished"] = "yes"
        _prepare(client, csrf)
    return client.post(f"/admin/import/{action}", data=data, follow_redirects=False)


def _prepare(client, csrf=None):
    """A finished Prepare in the slot, as Run… waits for, its list what
    the download folder holds now, which is all a run files: unless the
    slot holds one already, or a job that runs, whose refusal a test of
    Run… pressed beside it means to see. Its pre-check is made here rather
    than pressed, since many tests here stand a stub in for the job's
    body; the tests of the wait press Prepare."""
    jobs = client.app.state.pipeline_jobs
    if jobs.current is not None and (jobs.current.status == "running" or import_tabs.prepared(jobs.current)):
        return
    jobs.current = JobState(
        action="precheck", status="succeeded", started_at="2026-12-10T12:00:00+00:00",
        finished_at="2026-12-10T12:00:01+00:00", payload=run_dry_run(client.app.state.config),
    )


def _wait_for_job(client, timeout=5.0):
    deadline = time.time() + timeout
    jobs = client.app.state.pipeline_jobs
    while time.time() < deadline:
        if jobs.current is not None and jobs.current.status != "running":
            return jobs.current
        time.sleep(0.02)
    raise AssertionError("job did not finish in time")


def _start_thumbnails(client):
    """A library's *Start thumbnails*, whose backfill draws every library not
    paused. The Import page's *Start every library's thumbnails* went with
    its panel."""
    csrf = _extract_csrf(client.get("/admin/libraries").text)
    return client.post("/admin/libraries/1/thumbnails/start", data={"csrf_token": csrf}, follow_redirects=False)


def _wait_for_thumbnail_job(client, timeout=5.0):
    deadline = time.time() + timeout
    jobs = client.app.state.thumbnail_backfill_jobs
    while time.time() < deadline:
        if jobs.current is not None and jobs.current.status != "running":
            return jobs.current
        time.sleep(0.02)
    raise AssertionError("thumbnail backfill job did not finish in time")


def test_precheck_action_produces_report_summary(client, config):
    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})
    _login_as_admin(client)
    r = client.get("/admin/import")
    csrf = _extract_csrf(r.text)

    resp = _trigger(client, "precheck", csrf)
    assert resp.status_code == 303

    job = _wait_for_job(client)
    assert job.status == "succeeded"
    assert "couch clamp" in job.summary.lower()

    dashboard = client.get("/admin/import")
    assert '<span class="pipeline-state">Done.</span>' in dashboard.text


def test_run_deletes_source_and_makes_the_unit_permanent(client, config):
    # Source deletion is unconditional - a normal Run always deletes
    # each successfully-processed unit's stl_dl source immediately,
    # making it permanent.
    archive = config.stl_dl_path / "couch_clamp.zip"
    _make_zip(archive, {"model.stl": b"solid"})
    _login_as_admin(client)
    r = client.get("/admin/import")
    csrf = _extract_csrf(r.text)

    _trigger(client, "run", csrf)
    run_job = _wait_for_job(client)
    assert run_job.status == "succeeded"
    # Final content lives in stl_out (categorized), not stl_tmp (staging
    # only) - matches omnichest3d.execution.runner's own behavior.
    assert any(config.stl_out_path.rglob("*.stl"))
    assert not archive.exists()


# --- "every download has finished" ---


def test_run_s_question_is_a_pop_up_on_the_pipeline_page(client, config):
    """Asked: Run... opens its question in a pop-up on the Import page -
    "Make sure every download has finished", Continue and Cancel - where
    it was a page of its own. The link asks with HX-Request (base.html,
    data-fetch-modal) and gets the pop-up's body alone."""
    _login_as_admin(client)
    _prepare(client)

    run = re.search(r'<a class="button" href="/admin/import/run/confirm"[^>]*>', client.get("/admin/import/run").text)
    assert 'data-fetch-modal="Run the import?"' in run.group(0)

    body = client.get("/admin/import/run/confirm", headers={"HX-Request": "true"}).text
    assert "<html" not in body and "<h2>" not in body
    assert "<p>Make sure every download has finished.</p>" in body
    form = re.search(r'<form method="post" action="/admin/import/run" class="confirm-actions">.*?</form>', body, re.S)
    assert form is not None
    # Continue is the statement the run cannot start without.
    assert '<input type="hidden" name="downloads_finished" value="yes">' in form.group(0)
    assert '<button type="submit" class="danger">Continue</button>' in form.group(0)
    assert '<a class="button secondary" href="/admin/import/run" data-modal-dismiss>Cancel</a>' in form.group(0)
    assert 'type="checkbox"' not in body


def test_without_javascript_run_s_question_is_a_page(client, config):
    """The link still reaches it with JavaScript off: the same question
    and buttons, on a page, Cancel going back to the Import page's Run
    tab."""
    _login_as_admin(client)
    _prepare(client)

    page = client.get("/admin/import/run/confirm").text

    assert "<h2>Run the import?</h2>" in page
    assert "<p>Make sure every download has finished.</p>" in page
    assert '<input type="hidden" name="downloads_finished" value="yes">' in page
    assert ">Continue</button>" in page and 'href="/admin/import/run" data-modal-dismiss>Cancel</a>' in page


def test_continue_starts_the_run(client, config):
    """The pop-up's form as a browser sends it."""
    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})
    _login_as_admin(client)
    _prepare(client)
    body = client.get("/admin/import/run/confirm", headers={"HX-Request": "true"}).text
    data = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', body))

    resp = client.post("/admin/import/run", data=data, follow_redirects=False)

    # Confirming Run… opens the Run tab.
    assert resp.status_code == 303 and resp.headers["location"] == "/admin/import/run"
    assert client.app.state.pipeline_jobs.current is not None
    assert client.app.state.pipeline_jobs.current.action == "run"
    assert _wait_for_job(client, timeout=30).status != "running"


def _pipeline_job(client, action, status="running"):
    from omnichest3d.webui.pipeline_jobs import JobState

    client.app.state.pipeline_jobs.current = JobState(
        action=action, status=status, started_at="2026-11-27T21:00:00+00:00"
    )


def _lines(page):
    """The job's lines on a tab: its state, (i), Notes, items and log."""
    found = re.search(r'<(details|div) class="pipeline-lines".*?</\1>', page, re.S)
    return found.group(0) if found else ""


def _actions(page):
    return re.search(r'<div class="admin-actions" id="pipeline-actions"[^>]*>.*?</div>', page, re.S).group(0)


def test_the_job_line_says_done_in_words_not_the_code_s(client, config):
    """"precheck: succeeded" would read as code; the line says "Done."."""
    _make_zip(config.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    _login_as_admin(client)
    _trigger(client, "precheck", _extract_csrf(client.get("/admin/import").text))
    _wait_for_job(client)

    page = client.get("/admin/import").text

    assert '<span class="pipeline-state">Done.</span>' in page
    assert "precheck" not in _lines(page) and "succeeded" not in _lines(page)


@pytest.mark.parametrize(("action", "word"), [("run", "the run"), ("precheck", "Prepare"), ("tidy", "the tidy-up")])
def test_while_a_pipeline_action_runs_its_buttons_are_greyed(client, config, action, word):
    """Asked: during a run, Prepare and Run... are disabled, so the
    admin cannot start a second job by accident; the three jobs share
    one slot, so Prepare or the server's tidy-up of a cut-off run greys
    them too. Each says why in its tooltip, on its own tab."""
    _login_as_admin(client)
    _pipeline_job(client, action)

    prepare = _actions(client.get("/admin/import/prepare").text)
    run = _actions(client.get("/admin/import/run").text)

    wait = f'title="Wait for {word} to finish."'
    assert f'<button type="submit" disabled {wait}>Prepare</button>' in prepare
    assert f'<span class="button" aria-disabled="true" {wait}>Run&hellip;</span>' in run
    assert "Run&hellip;" not in prepare and "Prepare</button>" not in run
    assert "Undo" not in prepare + run
    assert "/admin/import/run/confirm" not in run
    assert "hx-swap-oob" not in prepare + run


def test_with_nothing_running_the_buttons_can_be_pressed(client, config):
    _login_as_admin(client)
    _pipeline_job(client, "precheck", status="succeeded")

    prepare = _actions(client.get("/admin/import/prepare").text)
    run = _actions(client.get("/admin/import/run").text)

    assert "disabled" not in prepare + run and "Wait for" not in prepare + run
    assert '<button type="submit">Prepare</button>' in prepare
    assert '<a class="button" href="/admin/import/run/confirm" data-fetch-modal="Run the import?"' in run


def test_a_redraw_while_the_action_runs_leaves_the_buttons_alone(client, config):
    """Out of band, the buttons would make every 3-second redraw of the
    job panel a whole swap, throwing away a selection in it (base.html):
    they are drawn with the page, and only the redraw that says the
    action ended draws them again."""
    _login_as_admin(client)
    _pipeline_job(client, "run")

    answer = client.get("/admin/import", headers={"HX-Request": "true"}).text

    assert 'id="job-status"' in answer and "hx-trigger" in answer
    assert "pipeline-actions" not in answer


def test_the_redraw_that_says_the_action_ended_enables_the_buttons(client, config):
    _login_as_admin(client)
    _pipeline_job(client, "precheck")
    assert "disabled" in _actions(client.get("/admin/import/run").text)
    _pipeline_job(client, "precheck", status="succeeded")

    # The Run tab polls while Prepare runs; the redraw that says Prepare
    # finished brings Run… back.
    answer = client.get("/admin/import/run", headers={"HX-Request": "true"}).text

    assert "hx-trigger" not in answer  # the poll ends with this answer
    actions = re.search(
        r'<div class="admin-actions" id="pipeline-actions" hx-swap-oob="true">.*?</div>', answer, re.S
    )
    assert actions is not None
    assert "disabled" not in actions.group(0)
    assert 'href="/admin/import/run/confirm"' in actions.group(0)
    # The page's own load draws them in place, not out of band.
    assert 'id="pipeline-actions">' in client.get("/admin/import").text


def test_run_s_question_lists_nothing_the_pre_check_shows(client, config):
    """Names typed and pack sets were read back on the old page; the
    pre-check report beside Run... shows both, so the pop-up says its
    one sentence."""
    _two_archives(config)
    csrf, planned = _precheck(client, config)
    _set_name(client, planned[0].unit.unit_id, "Skellion Bust Hand Named", csrf)
    for up in planned:
        _set_pack_set(client, up.unit.unit_id, "Skellion", csrf)

    body = client.get("/admin/import/run/confirm", headers={"HX-Request": "true"}).text

    assert "Skellion" not in body
    assert "<table" not in body
    assert re.sub(r"\{#.*?#\}|\s+", " ", body).count("<p>") == 1


def test_a_run_without_the_confirmation_starts_nothing(client, config):
    archive = config.stl_dl_path / "couch_clamp.zip"
    _make_zip(archive, {"model.stl": b"solid"})
    before = archive.read_bytes()
    _login_as_admin(client)
    _prepare(client)
    csrf = _extract_csrf(client.get("/admin/import").text)

    resp = client.post("/admin/import/run", data={"csrf_token": csrf}, follow_redirects=False)

    # Nothing is started, and the question is asked again.
    assert resp.status_code == 303
    assert resp.headers["location"] == "/admin/import/run/confirm" and said_by(resp) == {}
    assert client.app.state.pipeline_jobs.current.action == "precheck"
    assert client.app.state.library_lock.holder is None
    assert archive.read_bytes() == before
    assert not any(config.stl_out_path.rglob("*"))
    back = client.get(resp.headers["location"]).text
    assert "Make sure every download has finished." in back
    assert 'name="downloads_finished" value="yes"' in back


def test_an_empty_confirmation_is_no_confirmation(client, config):
    """The pop-up's Continue always sends the field, but anything else
    that posts could send it empty."""
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)

    resp = client.post(
        "/admin/import/run", data={"csrf_token": csrf, "downloads_finished": ""}, follow_redirects=False
    )

    assert resp.headers["location"] == "/admin/import/run/confirm"
    assert client.app.state.pipeline_jobs.current is None


def test_a_run_with_the_confirmation_starts(client, config):
    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})
    _login_as_admin(client)
    _prepare(client)
    csrf = _extract_csrf(client.get("/admin/import").text)

    resp = client.post(
        "/admin/import/run", data={"csrf_token": csrf, "downloads_finished": "yes"}, follow_redirects=False
    )

    assert resp.headers["location"] == "/admin/import/run"
    assert _wait_for_job(client).status == "succeeded"


def test_only_run_asks_for_the_confirmation(client, config):
    """Prepare deletes nothing, so it makes no statement Run needs."""
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)

    resp = client.post("/admin/import/precheck", data={"csrf_token": csrf}, follow_redirects=False)

    # Pressing Prepare opens the Prepare tab.
    assert resp.headers["location"] == "/admin/import/prepare"
    assert client.app.state.pipeline_jobs.current is not None
    _wait_for_job(client)


def test_the_other_confirm_pages_carry_no_downloads_box(client, config):
    """admin/confirm.html is shared; the box belongs to Run alone."""
    _login_as_admin(client)

    page = client.get("/admin/restart/confirm").text

    assert "Restart" in page
    assert "downloads_finished" not in page


def test_undo_is_gone_and_no_button_starts_a_tidy_up(client, config):
    """Undo goes, with its code, and the tidy-up of a run a restart cut
    off is the server's own, never a button's."""
    _login_as_admin(client)
    page = client.get("/admin/import").text
    csrf = _extract_csrf(page)

    assert "/admin/import/undo" not in page and ">Undo<" not in page
    for action in ("undo", "tidy"):
        resp = client.post(f"/admin/import/{action}", data={"csrf_token": csrf}, follow_redirects=False)
        assert resp.status_code == 404
    assert client.app.state.pipeline_jobs.current is None


def test_at_its_start_the_server_tidies_up_a_run_a_restart_cut_off(client, config, monkeypatch, caplog):
    """What the run half-made is taken back, its download still in
    stl_dl, the run marked finished, and the Import page says so."""
    from omnichest3d.execution import runner as runner_mod
    from omnichest3d.execution.run_state import read_current_run_pointer, read_run_meta
    from omnichest3d.webui.resume import resume_interrupted_work
    from tests.unit.test_cut_off_run import _cut_off

    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})

    def interrupted(journal, unit_id, display_name, raw_path, stl_dl_root):
        raise RuntimeError("the restart came first")

    real = runner_mod._delete_source
    monkeypatch.setattr(runner_mod, "_delete_source", interrupted)
    runner_mod.run_batch(config)
    monkeypatch.setattr(runner_mod, "_delete_source", real)
    _cut_off(config)
    assert any(config.stl_out_path.rglob("*.stl"))

    started = read_run_meta(config.config_path, read_current_run_pointer(config.config_path)).started_at
    with caplog.at_level(logging.INFO, logger="omnichest3d.webui.resume"):
        resumed = resume_interrupted_work(client.app, config)
    run = f"the unfinished run of {started[:10]} at {started[11:16]} UTC"
    assert resumed == [f"the tidy-up of {run}"]
    assert f"started the tidy-up of {run}, which a stop of the server cut off" in caplog.text
    assert "which the last stop of the server cut off" not in caplog.text
    job = _wait_for_job(client)

    assert job.action == "tidy" and job.status == "succeeded"
    assert not any(config.stl_out_path.rglob("*.stl"))
    assert (config.stl_dl_path / "couch_clamp.zip").exists()
    assert read_run_meta(config.config_path, read_current_run_pointer(config.config_path)).status == "completed"
    _login_as_admin(client)
    page = html.unescape(client.get("/admin/import").text)
    assert '<span class="pipeline-state">Done.</span>' in page
    assert "is tidied up." in page
    assert "  - couch clamp" in page or "  - couch_clamp" in page
    # Nothing waits, so a second start starts nothing.
    assert resume_interrupted_work(client.app, config) == []


def test_a_run_ended_by_an_error_is_tidied_up_saying_so(client, config, monkeypatch, caplog):
    """A run that failed on an error must not be logged as one "the last
    stop of the server cut off". The run writes its error down, and the
    start-up line names it."""
    from omnichest3d.execution import runner as runner_mod
    from omnichest3d.execution.run_state import read_current_run_pointer, read_run_meta
    from omnichest3d.webui.resume import resume_interrupted_work

    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})

    def fails(config_path, spent):
        raise PermissionError(13, "Permission denied", "/scratch/omnichest-136/library/Sorix3D/Jean Grey")

    monkeypatch.setattr(runner_mod.spent_choices, "forget", fails)
    with pytest.raises(PermissionError):
        runner_mod.run_batch(config)

    meta = read_run_meta(config.config_path, read_current_run_pointer(config.config_path))
    assert meta.status == "in_progress"
    assert meta.failed == "[Errno 13] Permission denied: '/scratch/omnichest-136/library/Sorix3D/Jean Grey'"
    with caplog.at_level(logging.INFO, logger="omnichest3d.webui.resume"):
        resume_interrupted_work(client.app, config)
    assert (
        f"started the tidy-up of the unfinished run of {meta.started_at[:10]} at {meta.started_at[11:16]} UTC, "
        f"which stopped on an error at {meta.failed_at[11:16]} UTC: {meta.failed}"
    ) in caplog.text
    assert "cut off" not in caplog.text
    job = _wait_for_job(client)
    assert job.action == "tidy" and job.status == "succeeded"
    # The pack it made stays: its download is gone.
    assert any(config.stl_out_path.rglob("*.stl"))


def test_a_run_meta_written_before_the_error_was_kept_reads_without_one():
    from omnichest3d.execution.run_state import RunMeta

    meta = RunMeta.from_dict({"run_id": "r", "status": "in_progress", "started_at": "2026-12-09T09:12:00+00:00"})

    assert meta.failed is None and meta.failed_at is None


# --- Run… waits for a Prepare that finished ---


def _greyed_run(page: str) -> str:
    return re.search(r'<span class="button" aria-disabled="true"[^>]*>Run&hellip;</span>', page).group(0)


@pytest.mark.parametrize(
    "slot",
    [None, ("precheck", "cancelled"), ("precheck", "failed"), ("run", "succeeded"), ("tidy", "succeeded")],
)
def test_run_waits_for_a_prepare_that_finished(client, config, slot):
    """Run is greyed before the first Prepare since the server started,
    after a stopped or failed one, and after a run or a tidy-up, whose
    downloads left need a Prepare of their own; its tooltip says so before
    the last run's time."""
    run_id = _point_at_a_run(config, "completed")
    _login_as_admin(client)
    if slot is not None:
        _pipeline_job(client, slot[0], status=slot[1])

    page = client.get("/admin/import/run").text

    assert "/admin/import/run/confirm" not in page
    run = _greyed_run(page)
    assert 'title="Press Prepare first. Last run: ' in run
    assert 'data-title-label="Press Prepare first. Last run: "' in run
    assert run_id not in page


def test_with_no_run_yet_run_says_to_press_prepare_first(client):
    _login_as_admin(client)

    assert 'title="Press Prepare first. No run yet."' in _greyed_run(client.get("/admin/import/run").text)


def test_while_a_library_is_added_run_does_not_say_to_press_prepare(client, config, monkeypatch):
    """Prepare is greyed too then, and the page's line says why."""
    from omnichest3d.webui import routes_admin_jobs

    monkeypatch.setattr(routes_admin_jobs, "intake_refusal", lambda *_a: "Adding Models is paused.")
    _login_as_admin(client)

    page = client.get("/admin/import/run").text

    assert 'title="No run yet."' in _greyed_run(page)
    assert "Press Prepare first" not in page


def test_a_run_pressed_without_a_prepare_starts_nothing(client, config):
    """Refused where the run starts, for a press from a page drawn before
    the slot's Prepare was replaced: nothing starts, and the Run tab's
    greyed button says why. Its question is not asked either."""
    archive = config.stl_dl_path / "couch_clamp.zip"
    _make_zip(archive, {"model.stl": b"solid"})
    before = archive.read_bytes()
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)

    confirm = client.get("/admin/import/run/confirm", follow_redirects=False)
    resp = client.post(
        "/admin/import/run", data={"csrf_token": csrf, "downloads_finished": "yes"}, follow_redirects=False
    )

    assert confirm.status_code == 303 and confirm.headers["location"] == "/admin/import/run"
    assert resp.status_code == 303 and resp.headers["location"] == "/admin/import/run" and said_by(resp) == {}
    assert client.app.state.pipeline_jobs.current is None
    assert client.app.state.library_lock.holder is None
    assert archive.read_bytes() == before
    assert not any(config.stl_out_path.rglob("*"))


def test_prepare_then_run_then_prepare_again(client, config):
    """The whole round: Prepare brings Run… back, and the run greys it
    again until the next Prepare."""
    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)

    client.post("/admin/import/precheck", data={"csrf_token": csrf}, follow_redirects=False)
    assert _wait_for_job(client).status == "succeeded"
    assert 'data-fetch-modal="Run the import?"' in _run_button(client.get("/admin/import/run").text)

    client.post(
        "/admin/import/run", data={"csrf_token": csrf, "downloads_finished": "yes"}, follow_redirects=False
    )
    run_job = _wait_for_job(client, timeout=30)

    assert run_job.action == "run" and run_job.status == "succeeded"
    assert "Press Prepare first." in _greyed_run(client.get("/admin/import/run").text)


def test_a_download_that_arrives_after_prepare_waits_for_the_next(client, config):
    """The run files what Prepare listed, leaves the later download in
    stl_dl, and its report and Summary say so on the Run tab."""
    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    client.post("/admin/import/precheck", data={"csrf_token": csrf}, follow_redirects=False)
    assert _wait_for_job(client).status == "succeeded"
    late = config.stl_dl_path / "Late arrival.zip"
    _make_zip(late, {"model.stl": b"solid"})

    client.post(
        "/admin/import/run", data={"csrf_token": csrf, "downloads_finished": "yes"}, follow_redirects=False
    )
    run_job = _wait_for_job(client, timeout=30)

    assert run_job.action == "run" and run_job.status == "succeeded"
    assert run_job.payload.not_listed == ["Late arrival"]
    assert not (config.stl_dl_path / "couch_clamp.zip").exists() and late.exists()
    page = html.unescape(client.get("/admin/import/run").text)
    assert "<h4>Not on Prepare's list (1)</h4>" in page
    assert "These downloads arrived or changed after Prepare, and are still in the download folder." in page
    assert "<tr><td>Late arrival</td></tr>" in page
    assert "<tr><th>Not on Prepare's list</th><td>1</td></tr>" in page


def test_run_confirm_gate_always_shown(client, config):
    # Every Run is the point of no return now (source deletion is
    # unconditional) - the confirm gate is no longer conditional on
    # anything.
    _login_as_admin(client)
    _prepare(client)

    r = client.get("/admin/import/run")
    assert "/admin/import/run/confirm" in r.text

    confirm = client.get("/admin/import/run/confirm")
    assert confirm.status_code == 200
    assert "Make sure every download has finished." in confirm.text


def test_second_trigger_while_running_does_not_start_a_second_job(client, config, monkeypatch):
    import threading

    gate = threading.Event()
    from omnichest3d.webui import routes_admin_jobs

    monkeypatch.setattr(routes_admin_jobs, "_run_action", lambda *_a, **_k: (gate.wait(2), "done")[1])

    _login_as_admin(client)
    r = client.get("/admin/import")
    csrf = _extract_csrf(r.text)

    _trigger(client, "precheck", csrf)
    first_started_at = client.app.state.pipeline_jobs.current.started_at

    _trigger(client, "run", csrf)
    assert client.app.state.pipeline_jobs.current.action == "precheck"
    assert client.app.state.pipeline_jobs.current.started_at == first_started_at

    gate.set()
    _wait_for_job(client)


def test_dashboard_stops_polling_once_job_is_no_longer_running(client, config):
    """Regression test: the job-status block used to poll every 3s forever
    via a wrapper div that never got swapped out, tearing down and
    rebuilding the (potentially long) report block indefinitely and
    yanking page scroll back to the top while someone was still reading
    it. Polling must stop once the job has actually finished - and that
    means dropping hx-get entirely, not just hx-trigger: htmx defaults an
    element with hx-get and no explicit hx-trigger to trigger="click",
    so leaving hx-get behind on its own turned every click (including the
    one that fires on mouseup when finishing a text selection) into an
    outerHTML swap that blew away the selection and reset scroll."""
    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})
    _login_as_admin(client)
    r = client.get("/admin/import")
    csrf = _extract_csrf(r.text)

    _trigger(client, "precheck", csrf)
    _wait_for_job(client)

    dashboard = client.get("/admin/import")
    # hx-trigger is checked on the #job-status element itself rather than
    # on the whole page: the pre-check report inside it now carries an
    # hx-trigger="change" on every editable pack name, and those are not
    # polling. hx-get is still checked page-wide - the edits post.
    opening_tag = re.search(r'<div id="job-status"[^>]*>', dashboard.text)
    assert opening_tag is not None
    assert "hx-trigger" not in opening_tag.group()
    # The top bar's progress control asks for itself on every page;
    # nothing else may poll.
    assert re.findall(r'hx-get="([^"]+)"', dashboard.text) == ["/activity"]


def test_dashboard_keeps_polling_while_job_is_running(client, config, monkeypatch):
    import threading

    from omnichest3d.webui import routes_admin_jobs

    gate = threading.Event()
    monkeypatch.setattr(routes_admin_jobs, "_run_action", lambda *_a, **_k: (gate.wait(2), "done")[1])

    _login_as_admin(client)
    r = client.get("/admin/import")
    csrf = _extract_csrf(r.text)

    _trigger(client, "precheck", csrf)
    dashboard = client.get("/admin/import")
    assert 'hx-trigger="every 3s"' in dashboard.text

    gate.set()
    _wait_for_job(client)


def test_dashboard_has_no_polling_before_any_job_has_run(client, config):
    _login_as_admin(client)
    dashboard = client.get("/admin/import")
    assert "No import has been run yet this session" in dashboard.text
    # The top bar's progress control asks for itself on every page;
    # nothing else may poll.
    assert re.findall(r'hx-get="([^"]+)"', dashboard.text) == ["/activity"]


def test_pipeline_routes_403_for_viewer(client, config):
    from omnichest3d import library_db
    from omnichest3d.webui.auth import hash_password

    _login_as_admin(client)
    conn = library_db.connect(config.config_path)
    user_id = library_db.add_user(conn, "viewer", role="viewer")
    library_db.set_user_password_hash(conn, user_id, hash_password("testpass123"))
    conn.close()
    client.cookies.delete("omnichest_session")
    r = client.get("/login")
    csrf = _extract_csrf(r.text)
    client.post(
        "/login",
        data={"display_name": "viewer", "password": "testpass123", "csrf_token": csrf},
        follow_redirects=False,
    )

    assert client.get("/admin/import").status_code == 403
    assert client.post("/admin/import/precheck", data={"csrf_token": "x"}).status_code == 403


def test_thumbnail_backfill_action_after_run(client, config):
    """The manual button, which still works on its own - here it is
    pressed after the run's own chained backfill has finished, which is
    the ordinary case now."""
    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})
    _login_as_admin(client)
    r = client.get("/admin/import")
    csrf = _extract_csrf(r.text)

    _trigger(client, "run", csrf)
    _wait_for_job(client)
    _wait_for_thumbnail_job(client)  # the one the run chained

    resp = _start_thumbnails(client)
    assert resp.status_code == 303
    job = _wait_for_thumbnail_job(client)

    assert job.status == "succeeded"
    assert "Finished drawing thumbnails." in job.summary


def test_thumbnail_backfill_tells_the_operator_why_a_model_produced_nothing(client, config, monkeypatch):
    """End to end: "model.stl" here holds the five bytes b"solid" - an
    STL that starts correctly and then stops, which numpy-stl rejects.
    The panel must not print "skipped (could not render)" for that and
    for every other cause alike."""
    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _trigger(client, "run", csrf)
    _wait_for_job(client)
    _wait_for_thumbnail_job(client)  # the one the run chained
    # A new drawing: the failure the run's own backfill recorded no
    # longer stands, and this press tries it again.
    _a_new_drawing(monkeypatch)

    _start_thumbnails(client)
    job = _wait_for_thumbnail_job(client)

    assert job.status == "succeeded"
    assert "1 model produced no thumbnail." in job.summary
    # A real failure, so it lands in the one bucket phrased as work -
    # and the summary must not open by calling the whole count harmless.
    assert "1 failed. Reason below:" in job.summary
    assert "1 could not be read" in job.summary
    # The line that introduced the buckets is gone, and the list of
    # files is a link under the panel, not a path in the text.
    assert "A backfill has to open a file" not in job.summary
    assert "/admin/thumbnails/skipped" not in job.summary
    # The per-model line in the live panel: the loader's own words,
    # which used to be discarded at the swallow site.
    assert "skipped - unreadable (AssertionError:" in "\n".join(job.progress.log_lines)


def test_a_trimmed_log_says_how_much_it_dropped():
    """The live cap is 500 lines. A finished panel showing 500 of a
    10,653-model backfill must not look like the whole thing."""
    from omnichest3d.webui.pipeline_jobs import JobState, PipelineJobRunner
    from omnichest3d.webui.routes_admin_jobs import _LiveThumbnailProgress

    jobs = PipelineJobRunner()
    jobs.current = JobState(action="thumbnails", status="running", started_at="2026-09-09T00:00:00+00:00")
    progress = _LiveThumbnailProgress(jobs)
    progress.scan_finished(600, 1)
    for i in range(600):
        progress.unit_finished(i, 600, f"m{i}.stl", 1024, 0.5, True, "")

    snapshot = jobs.current.progress
    assert len(snapshot.log_lines) == 500
    # 600 per-model lines plus the one scan_finished wrote.
    assert snapshot.log_lines_total == 601


def test_thumbnail_backfill_does_not_block_or_get_blocked_by_pipeline_actions(client, config, monkeypatch):
    # The actual fix: a long-running thumbnail backfill and the main
    # pipeline run on independent job slots, so neither blocks the other.
    import threading

    from omnichest3d.webui import routes_admin_jobs

    gate = threading.Event()
    monkeypatch.setattr(routes_admin_jobs, "_run_action", lambda *_a, **_k: (gate.wait(2), "done")[1])
    monkeypatch.setattr(
        routes_admin_jobs, "_run_thumbnail_backfill", lambda config, jobs, cancel: (gate.wait(2), "done")[1]
    )

    _login_as_admin(client)
    r = client.get("/admin/import")
    csrf = _extract_csrf(r.text)

    _trigger(client, "run", csrf)  # main pipeline job now "running" (blocked on gate)
    assert client.app.state.pipeline_jobs.current.status == "running"

    thumb_resp = _start_thumbnails(client)
    assert thumb_resp.status_code == 303
    assert client.app.state.thumbnail_backfill_jobs.current is not None
    assert client.app.state.thumbnail_backfill_jobs.current.status == "running"

    gate.set()
    _wait_for_job(client)
    _wait_for_thumbnail_job(client)


def test_prepare_comes_before_run(client, config):
    """The tabs, in the order the work goes."""
    _login_as_admin(client)
    dashboard = client.get("/admin/import")

    order = [dashboard.text.index(f'href="/admin/import/{tab}"') for tab in ("prepare", "run")]
    assert order == sorted(order)


# --- the two tabs (webui/import_tabs.py) ---


def _selected_tab(page: str) -> str:
    [tab] = re.findall(r'<a href="/admin/import/(\w+)" class="pipeline-tab is-selected" aria-current="page">', page)
    return tab


@pytest.mark.parametrize(
    ("action", "tab"), [(None, "prepare"), ("precheck", "prepare"), ("run", "run"), ("tidy", "run")]
)
def test_the_page_opens_on_the_tab_of_the_latest_job(client, config, action, tab):
    _login_as_admin(client)
    if action is not None:
        _pipeline_job(client, action, status="succeeded")

    assert _selected_tab(client.get("/admin/import").text) == tab


@pytest.mark.parametrize("tab", ["prepare", "run"])
def test_each_tab_is_an_address_of_its_own(client, config, tab):
    """A reload, the Back button and a bookmark keep the tab, whatever
    job ran last."""
    _login_as_admin(client)
    for action in ("precheck", "run"):
        _pipeline_job(client, action, status="succeeded")

        page = client.get(f"/admin/import/{tab}")

        assert page.status_code == 200 and _selected_tab(page.text) == tab
        assert "<h2>Import</h2>" in page.text


# --- the job's lines ---


def _running_with(client, action, **progress):
    from omnichest3d.webui.pipeline_jobs import JobState, ProgressSnapshot

    client.app.state.pipeline_jobs.current = JobState(
        action=action,
        status="running",
        started_at="2026-12-09T15:00:00+00:00",
        progress=ProgressSnapshot(**progress),
    )


@pytest.mark.parametrize(("action", "tab"), [("precheck", "prepare"), ("run", "run")])
def test_a_running_job_s_log_is_folded_under_processing_with_its_items_and_bar(client, config, action, tab):
    """Closed by default, the log under the line; the percentage written
    twice, over the track and in the fill, so it reads over either."""
    _login_as_admin(client)
    _running_with(client, action, log_lines=("Checking a.zip",), log_lines_total=1, total=19, completed=1)

    lines = _lines(client.get(f"/admin/import/{tab}").text)

    assert lines.startswith(f'<details class="pipeline-lines" id="pipeline-log-{tab}">')
    summary = lines.split("</summary>", 1)[0]
    assert '<span class="pipeline-state">Processing…</span>' in summary
    assert "Items: 1/19" in summary
    assert (
        '<span class="items-bar" role="progressbar" aria-valuenow="1" aria-valuemin="0" aria-valuemax="19">'
    ) in summary
    assert summary.count('<span class="items-bar-text">5%</span>') == 2
    assert '<span class="items-bar-fill" style="width: 5%">' in summary
    assert "Checking a.zip" in lines.split("</summary>", 1)[1]
    assert " open" not in lines.split(">", 1)[0]
    # Nothing to show on hover while it runs.
    assert "help-mark" not in lines and "Notes" not in lines


def test_the_items_count_reads_counting_until_the_scan_has_counted(client, config):
    _login_as_admin(client)
    _running_with(client, "precheck", log_lines=("Scanning stl_dl",), log_lines_total=1)

    lines = _lines(client.get("/admin/import/prepare").text)

    assert '<span class="pipeline-items">Items: counting…</span>' in lines
    assert "items-bar" not in lines


def test_the_percentage_is_rounded_down_and_the_counts_grouped(client, config):
    """99.9% is not done: the bar says 99% until the last item is."""
    _login_as_admin(client)
    _running_with(client, "run", log_lines=("x",), log_lines_total=1, total=1000, completed=999)

    lines = _lines(client.get("/admin/import/run").text)

    assert "Items: 999/1,000" in lines
    assert '<span class="items-bar-text">99%</span>' in lines


def test_a_log_cut_to_its_last_lines_says_so_and_one_whole_keeps_the_line_hidden(client, config):
    """The line is always there, hidden until it is true: a redraw that
    changed how many elements the log holds would draw it whole, folding
    it shut."""
    _login_as_admin(client)
    _running_with(client, "precheck", log_lines=("a", "b"), log_lines_total=2, total=5, completed=2)
    whole = _lines(client.get("/admin/import/prepare").text)
    _running_with(client, "precheck", log_lines=("a", "b"), log_lines_total=900, total=5, completed=2)
    cut = _lines(client.get("/admin/import/prepare").text)

    assert '<p class="meta pipeline-log-cap" hidden>' in whole
    assert '<p class="meta pipeline-log-cap">The last 2 of 900 lines.</p>' in cut


def test_the_server_s_tidy_up_says_what_it_is_doing_while_it_runs(client, config):
    _login_as_admin(client)
    _running_with(client, "tidy", log_lines=("Taking back Dragon",), log_lines_total=1)

    assert "Tidying up the cut-off run…" in _lines(client.get("/admin/import/run").text)


def test_a_finished_prepare_reads_done_with_its_summary_and_notes_on_hover(client, config):
    """The (i) shows the Summary, Items where it said Dataset items, and
    Attention required counted by issue; Notes, the kinds of download.
    The report below has neither."""
    _make_zip(config.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    (config.stl_dl_path / "photo.png").write_bytes(b"x")
    _login_as_admin(client)
    _trigger(client, "precheck", _extract_csrf(client.get("/admin/import").text))
    assert _wait_for_job(client).status == "succeeded"

    page = client.get("/admin/import/prepare").text
    lines = _lines(page)
    summary = lines.split("</summary>", 1)[0]

    first = summary.split('<span class="pipeline-items">', 1)[0]
    assert first.index("Done.") < first.index('aria-label="Summary"') < first.index(">Notes</button>")
    assert 'aria-describedby="pipeline-summary-prepare">i</button>' in summary
    tip = re.search(r'<span class="help-text pipeline-summary" id="pipeline-summary-prepare".*?</span>', summary)
    assert "<tr><th>Items</th><td>2</td></tr>" in tip.group(0)
    assert '<td colspan="2">No matching download: 1</td>' in tip.group(0)
    notes = re.search(r'id="pipeline-notes-prepare" role="tooltip">(.*?)</span>', summary).group(1)
    assert "<strong>Single archive: 1</strong>" in notes
    # The report, below the lines, starts at its own sections.
    report = page.split('<div id="precheck-report"', 1)[1]
    assert "<h4>Summary</h4>" not in report and "Needs-attention reasons" not in report
    assert "Dataset items" not in page
    assert page.index("pipeline-lines") < page.index('<div id="precheck-report"')


def test_after_a_restart_the_sentence_under_done_says_the_choices_are_saved(client, config):
    """The page left open shows Done., and the report's first line,
    revealed once the server says it no longer holds the list, tells what
    to do."""
    _make_zip(config.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    _login_as_admin(client)
    _trigger(client, "precheck", _extract_csrf(client.get("/admin/import").text))
    _wait_for_job(client)

    page = html.unescape(client.get("/admin/import/prepare").text)

    gone = page.index('<p class="precheck-gone" role="alert" hidden>')
    assert page.index('<span class="pipeline-state">Done.</span>') < gone
    assert "Your names, categories, tags and choices are saved: press Prepare to continue." in page[gone:]


def test_a_stopped_prepare_says_stopped_and_how_far_it_got(client, config):
    """No Summary to show, since a stopped Prepare keeps no list."""
    from omnichest3d.webui.pipeline_jobs import JobState

    _login_as_admin(client)
    client.app.state.pipeline_jobs.current = JobState(
        action="precheck",
        status="cancelled",
        started_at="2026-12-09T15:00:00+00:00",
        summary='<p class="report-note">Prepare stopped after 3 items.</p>',
    )

    page = client.get("/admin/import/prepare").text

    assert '<span class="pipeline-state">Stopped.</span>' in _lines(page)
    assert "help-mark" not in _lines(page)
    assert page.index("Stopped.") < page.index("Prepare stopped after 3 items.")


def test_a_failed_job_says_failed_with_the_reason_under_it(client, config):
    from omnichest3d.webui.pipeline_jobs import JobState

    _login_as_admin(client)
    client.app.state.pipeline_jobs.current = JobState(
        action="run", status="failed", started_at="2026-12-09T15:00:00+00:00", error="stl_out is not mounted"
    )

    page = client.get("/admin/import/run").text

    assert '<span class="pipeline-state">Failed.</span>' in _lines(page)
    assert page.index("Failed.") < page.index('<pre class="job-output job-error">stl_out is not mounted</pre>')


def test_a_finished_run_reads_done_with_its_summary_and_its_report_below(client, config):
    """The (i) shows the run's Summary, Items where it said Dataset
    items; the report keeps the rest."""
    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})
    _login_as_admin(client)
    _trigger(client, "run", _extract_csrf(client.get("/admin/import/run").text))
    assert _wait_for_job(client).status == "succeeded"

    page = client.get("/admin/import/run").text
    lines = _lines(page)

    assert '<span class="pipeline-state">Done.</span>' in lines
    tip = re.search(r'id="pipeline-summary-run" role="tooltip">(.*?)</table></span>', lines).group(1)
    assert "<tr><th>Items</th><td>1</td></tr>" in tip and "<tr><th>Extracted</th><td>1</td></tr>" in tip
    assert "Notes" not in lines
    assert "<h4>Imported items (1)</h4>" in page and "<h4>Summary</h4>" not in page


def test_an_edit_that_moves_a_row_draws_the_summary_s_counts_again(client, config):
    """The counts behind the (i) follow the list: an edit that moves a
    row between sections sends the Summary again, out of band."""
    _two_archives(config)
    csrf, planned = _precheck(client, config)

    alone = _set_pack_set(client, planned[0].unit.unit_id, "Skellion", csrf)

    tip = re.search(
        r'<span class="help-text pipeline-summary" id="pipeline-summary-prepare" role="tooltip" hx-swap-oob="true">'
        r"(.*?)</span>",
        alone.text,
    ).group(1)
    assert "<tr><th>Attention required</th><td>1</td></tr>" in tip
    assert '<td colspan="2">Incomplete pack set: 1</td>' in tip


def test_each_tab_shows_the_job_only_when_it_is_its_own(client, config):
    _login_as_admin(client)
    _pipeline_job(client, "precheck", status="succeeded")

    assert "Done." in _lines(client.get("/admin/import/prepare").text)
    assert _lines(client.get("/admin/import/run").text) == ""

    _pipeline_job(client, "run", status="succeeded")

    assert "Done." in _lines(client.get("/admin/import/run").text)
    assert _lines(client.get("/admin/import/prepare").text) == ""


def test_after_a_run_the_prepare_tab_says_to_press_prepare_again(client, config):
    """Its list is gone with the run, which filed and deleted the
    downloads it listed. Not while the run goes: Prepare is greyed then,
    and says why."""
    _login_as_admin(client)
    _pipeline_job(client, "run")
    assert "Press Prepare for the downloads left." not in client.get("/admin/import/prepare").text

    _pipeline_job(client, "run", status="succeeded")

    assert "<p>Press Prepare for the downloads left.</p>" in client.get("/admin/import/prepare").text
    assert "Press Prepare for the downloads left." not in client.get("/admin/import/run").text


@pytest.mark.parametrize(("tab", "other"), [("prepare", "run"), ("run", "precheck")])
def test_a_tab_polls_while_the_other_tab_s_job_goes_and_gives_its_button_back(client, config, tab, other):
    """Its button is greyed while the other tab's job runs, so its panel
    asks its own address until the job ends; the last answer draws the
    button again, enabled."""
    _login_as_admin(client)
    _pipeline_job(client, other)

    page = client.get(f"/admin/import/{tab}").text
    assert f'hx-get="/admin/import/{tab}"' in page
    assert ">Stop</button>" not in page

    _pipeline_job(client, other, status="succeeded")
    answer = client.get(f"/admin/import/{tab}", headers={"HX-Request": "true"}).text

    assert "hx-trigger" not in answer
    actions = re.search(r'<div class="admin-actions" id="pipeline-actions" hx-swap-oob="true">.*?</div>', answer, re.S)
    assert actions is not None and "disabled" not in actions.group(0)
    assert ("Prepare</button>" if tab == "prepare" else "/admin/import/run/confirm") in actions.group(0)


def test_the_run_tab_names_what_a_cut_off_run_s_tidy_up_left(client, config):
    """Whatever job the slot holds by then: a Prepare since the server's
    start replaced the tidy-up that said it."""
    from omnichest3d.execution.run_state import RunMeta, write_current_run_pointer, write_run_meta

    meta = RunMeta(
        run_id="run-cut",
        status="in_progress",
        started_at="2026-12-09T09:12:00+00:00",
        not_taken_back=[["Dragon", "Dragon/sub/x.stl: permission denied"]],
    )
    write_run_meta(config.config_path, meta)
    write_current_run_pointer(config.config_path, "run-cut")
    _login_as_admin(client)
    _pipeline_job(client, "precheck", status="succeeded")

    run = html.unescape(client.get("/admin/import/run").text)

    assert (
        "The unfinished run of 2026-12-09 at 09:12 UTC is not tidied up yet: 1 download could not be taken back. "
        "Fix what stopped it and press Run…, which tries again first:\n  - Dragon: Dragon/sub/x.stl: "
        "permission denied</pre>"
    ) in run
    assert "is not tidied up yet" not in client.get("/admin/import/prepare").text


# --- Reconcile and Cover Backfill left the page ---


def test_reconcile_and_the_cover_backfill_have_no_page_and_no_route(client, config):
    """A library's refresh does their work, for its own library: the
    Import page holds only its two tabs, and the command line keeps
    `reconcile` and `covers` for development."""
    _login_as_admin(client)
    page = client.get("/admin/import").text
    csrf = _extract_csrf(page)
    for gone in ("Reconcile Library", "Run Reconcile", "Cover Backfill", "Run Cover Backfill", "Makes the library"):
        assert gone not in page, gone
    for address in ("/admin/reconcile", "/admin/covers/backfill"):
        assert client.post(address, data={"csrf_token": csrf}, follow_redirects=False).status_code in (404, 405)
        assert client.get(f"{address}/status").status_code == 404
    assert not hasattr(client.app.state, "reconcile_jobs") and not hasattr(client.app.state, "cover_backfill_jobs")



# --- a rejected click says so ---
#
# PipelineJobRunner.start returning False is deliberate and already
# tested (test_second_trigger_while_running_does_not_start_a_second_job
# proves the second job doesn't start). What was missing is the other
# half: the user being told. These assert the notice, not the refusal.


def _hold_pipeline_job(client, monkeypatch):
    """Start a pipeline job and keep it running until the returned event
    is set, so a second click lands while the slot is genuinely taken."""
    import threading

    from omnichest3d.webui import routes_admin_jobs

    gate = threading.Event()
    monkeypatch.setattr(
        routes_admin_jobs, "_run_action", lambda *_a, **_k: (gate.wait(5), "done")[1]
    )
    return gate


def test_a_second_pipeline_click_says_the_slot_is_busy(client, config, monkeypatch):
    gate = _hold_pipeline_job(client, monkeypatch)
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)

    _trigger(client, "precheck", csrf)
    resp = _trigger(client, "run", csrf)

    assert resp.headers["location"] == "/admin/import/run" and said_by(resp) == {"busy": "pipeline"}
    assert "Preparing the downloads is already running." in client.get(resp.headers["location"]).text

    gate.set()
    _wait_for_job(client)


def test_a_second_thumbnail_backfill_click_is_not_refused(client, config, monkeypatch):
    """A library's Start thumbnails starts those of every library not
    paused, and a backfill already going reaches them in their turn:
    nothing to refuse."""
    import threading

    from omnichest3d.webui import routes_admin_jobs

    gate = threading.Event()
    monkeypatch.setattr(
        routes_admin_jobs, "_run_thumbnail_backfill", lambda config, jobs, cancel: (gate.wait(5), "done")[1]
    )
    _login_as_admin(client)

    _start_thumbnails(client)
    resp = _start_thumbnails(client)

    assert resp.headers["location"] == "/admin/libraries?library=1"
    gate.set()
    _wait_for_thumbnail_job(client)


def test_the_busy_notice_clears_itself_once_the_job_ends(client, config, monkeypatch):
    """A stale ?busy= URL must not keep accusing the user.

    This is what makes the marker safe without flash storage: the notice
    is a function of whether that slot is running NOW, not of the query
    string.
    """
    gate = _hold_pipeline_job(client, monkeypatch)
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _trigger(client, "precheck", csrf)
    _trigger(client, "run", csrf)

    assert "already running" in visit(client, "/admin/import", busy="pipeline").text

    gate.set()
    _wait_for_job(client)

    assert "already running" not in visit(client, "/admin/import", busy="pipeline").text


def test_an_unknown_busy_value_renders_nothing(client, config):
    _login_as_admin(client)

    r = visit(client, "/admin/import", busy="nonsense")

    assert r.status_code == 200
    assert "already running" not in r.text


def test_the_busy_notice_is_not_in_the_polled_partial(client, config, monkeypatch):
    """It lives in admin/import.html, outside #job-status.

    If it ever moves inside, the next 3-second poll erases it - which is
    the failure this placement exists to prevent.
    """
    gate = _hold_pipeline_job(client, monkeypatch)
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _trigger(client, "precheck", csrf)
    _trigger(client, "run", csrf)

    polled = client.get("/admin/import?busy=pipeline", headers={"hx-request": "true"})

    assert "already running" not in polled.text

    gate.set()
    _wait_for_job(client)


# --- the thumbnail panel says how many are rendering at once ---
#
# Reported: a per-model line read "rendered in 00:15.975" while a new
# line appeared every four seconds, so the reported time looked 4x too
# large. It was not - four models were rendering at once, and the panel
# said nothing about that. Measured on the reported model: 10.71 s
# alone, 14-16 s each with four in flight, one finishing every 4.25 s.


def _thumbnail_log(workers: int, total: int = 10_653) -> str:
    from omnichest3d.webui.pipeline_jobs import JobState, PipelineJobRunner
    from omnichest3d.webui.routes_admin_jobs import _LiveThumbnailProgress

    jobs = PipelineJobRunner()
    # Set directly rather than via start(): update_progress no-ops once a
    # job finishes, and a lambda job finishes before the next line runs.
    jobs.current = JobState(action="thumbnails", status="running", started_at="2026-09-01T00:00:00+00:00")
    progress = _LiveThumbnailProgress(jobs)
    progress.scan_finished(total, workers)
    return jobs.current.progress.log_lines[-1]


def test_the_panel_states_the_concurrency():
    line = _thumbnail_log(workers=4)
    assert "10653 models missing a thumbnail" in line
    assert "4 at a time" in line
    # The sentence has to defuse the miscount, not just mention a number:
    # the reader is counting the gap between lines, not the render.
    assert "each line reports" in line


def test_a_serial_backfill_claims_no_concurrency():
    line = _thumbnail_log(workers=1, total=1)
    assert line == "1 model missing a thumbnail."
    assert "at a time" not in line


# --- the panel's throughput and ETA ---


def _thumbnail_progress(seconds_per_completion: float = 4.25):
    """The live adapter with a clock the test drives: 4 workers, one
    model completing every 4.25s, each reporting ~16s."""
    from omnichest3d.webui.pipeline_jobs import JobState, PipelineJobRunner
    from omnichest3d.webui.routes_admin_jobs import _LiveThumbnailProgress

    jobs = PipelineJobRunner()
    jobs.current = JobState(action="thumbnails", status="running", started_at="2026-09-01T00:00:00+00:00")
    progress = _LiveThumbnailProgress(jobs)
    done = {"n": 0}
    progress._rate._clock = lambda: seconds_per_completion * done["n"]

    def complete(index: int, total: int) -> None:
        done["n"] = index + 1
        # 118.6 MB is the real model this estimator was calibrated on.
        progress.unit_finished(index, total, "Base/Big/Logo_1.stl", 124_363_571, 15.975, True, "")

    return jobs, progress, complete


def test_the_panel_estimates_from_completions_not_reported_render_time():
    """The reported per-model time is ~16s and a model lands every
    ~4.25s. The ETA must follow the second number - built from the
    first it would be nearly 4x too long."""
    jobs, progress, complete = _thumbnail_progress()
    progress.scan_started()
    progress.scan_finished(10_653, 4)
    for index in range(10):
        complete(index, 10_653)

    note = jobs.current.progress.rate_note
    assert "4.2s per model" in note
    assert "10,643 to go" in note
    # 10,643 x 4.25s = 12h 33m, not the 47h a 16s-per-model estimate gives;
    # 42 seconds in, its basis is not said.
    assert note.endswith("12 hours, 33 minutes left")


def test_the_panel_shows_no_estimate_until_it_means_something():
    jobs, progress, complete = _thumbnail_progress()
    progress.scan_started()
    progress.scan_finished(10_653, 4)
    complete(0, 10_653)
    assert jobs.current.progress.rate_note is None
    complete(1, 10_653)
    assert jobs.current.progress.rate_note is None
    complete(2, 10_653)
    assert jobs.current.progress.rate_note is not None


def test_the_time_left_note_survives_the_next_models_start():
    """The estimate goes out with a model that finishes, and the next
    model's start - milliseconds later, with four rendering at once - must
    not publish a snapshot without it, or the 3-second poll almost never
    sees one."""
    from datetime import UTC, datetime

    jobs, progress, complete = _thumbnail_progress()
    progress._now = lambda: datetime(2026, 10, 12, 18, 0, tzinfo=UTC)
    progress.scan_started()
    progress.scan_finished(10_653, 4)
    for index in range(10):
        complete(index, 10_653)
        progress.unit_started(index + 4, 10_653, "Base/Big/Logo_2.stl", 124_363_571)

    snapshot = jobs.current.progress
    assert snapshot.current.startswith("Processing Base/Big/Logo_2.stl")
    assert snapshot.rate_note == (
        "4.2s per model · 10,643 to go · 12 hours, 33 minutes left"
    )
    assert snapshot.time_left == "12 hours, 33 minutes left"
    # 10,643 models at 4.25 s each is 45,232.75 s after 18:00.
    assert snapshot.finishes_at == "2026-10-13T06:33:52+00:00"


def test_a_new_pass_starts_with_no_estimate():
    """A resumed backfill measures its own pace from its own start; the
    last pass's estimate is not carried into it."""
    jobs, progress, complete = _thumbnail_progress()
    progress.scan_started()
    progress.scan_finished(10_653, 4)
    for index in range(10):
        complete(index, 10_653)

    progress.scan_finished(500, 4)
    progress.unit_started(0, 500, "Base/Big/Logo_1.stl", 124_363_571)

    snapshot = jobs.current.progress
    assert (snapshot.rate_note, snapshot.time_left, snapshot.finishes_at) == (None, None, None)


def test_the_estimate_disappears_on_the_last_model():
    jobs, progress, complete = _thumbnail_progress()
    progress.scan_started()
    progress.scan_finished(5, 4)
    for index in range(5):
        complete(index, 5)
    assert jobs.current.progress.rate_note is None


def test_a_running_job_s_count_has_thousands_separators():
    """The backfill's panel read "31639 / 711071" while the rate note
    beside it said "679,432 to go"."""
    from omnichest3d.webui.templating import templates

    jobs, progress, complete = _thumbnail_progress()
    progress.scan_finished(711_071, 4)
    complete(31_638, 711_071)

    line = str(templates.env.get_template("_macros.html").module.job_line(jobs.current, "thumbnails"))

    assert "Items: 31,639/711,071 " in line


# --- editing a planned unit's name straight from the pre-check ---


def _precheck(client, config):
    """Run a pre-check and return (csrf, the one planned unit's id)."""
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _trigger(client, "precheck", csrf)
    job = _wait_for_job(client)
    assert job.status == "succeeded"
    planned = [up for up in job.payload.unit_plans if up.outcome is UnitOutcome.PLANNED]
    return csrf, planned


def _set_name(client, unit_id, name, csrf, *, htmx=True, reset=False):
    """The in-place path by default (what a browser with JavaScript
    does); htmx=False is the same POST from a plain form submission."""
    data = {"csrf_token": csrf, "new_name": name}
    if reset:
        data["reset"] = "1"
    return client.post(
        f"/admin/import/units/{unit_id}/name",
        data=data,
        headers={"HX-Request": "true"} if htmx else {},
        follow_redirects=False,
    )


def test_the_page_drawn_without_the_token_cookie_carries_one_token(client, config):
    """The pre-check report is drawn in Python and the page around it
    from a template, both asking for the request's token; a browser that
    has lost the cookie gets one token, the same in the report's forms,
    the page's and the cookie."""
    _make_zip(config.stl_dl_path / "Heron bambu 7 colors v2.zip", {"model.stl": b"solid"})
    _, planned = _precheck(client, config)
    client.cookies.delete("omnichest_csrf")

    resp = client.get("/admin/import")

    assert name_cell_id(planned[0].unit.unit_id) in resp.text
    tokens = re.findall(r'name="csrf_token" value="([^"]+)"', resp.text)
    assert len(tokens) > 3
    assert set(tokens) == {client.cookies.get("omnichest_csrf")}


def test_a_typed_name_becomes_the_planned_folder_name(client, config):
    _make_zip(config.stl_dl_path / "Heron bambu 7 colors v2.zip", {"model.stl": b"solid"})
    csrf, planned = _precheck(client, config)
    unit_id = planned[0].unit.unit_id

    resp = _set_name(client, unit_id, "Heron Bambu 7 colors version 2", csrf)

    assert resp.status_code == 200
    assert 'value="Heron Bambu 7 colors version 2"' in resp.text
    # It is a decision about the run, not a decoration on a page: the
    # next pre-check and the run itself both read it back.
    assert name_overrides.load(config.config_path) == {unit_id: "Heron Bambu 7 colors version 2"}
    plan = run_dry_run(config).unit_plans[0]
    assert plan.destination.stl_tmp_folder_name == "Heron Bambu 7 colors version 2"


def test_the_edit_survives_a_page_reload(client, config):
    # The rendered summary is what a full page load shows, so it has to
    # move with the report or the edit would appear to vanish.
    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})
    csrf, planned = _precheck(client, config)
    _set_name(client, planned[0].unit.unit_id, "Couch Clamp Mk II", csrf)

    dashboard = client.get("/admin/import")
    assert 'value="Couch Clamp Mk II"' in dashboard.text


def test_an_edit_answers_with_its_own_cell_and_nothing_else(client, config):
    """The whole point of the shape.

    Every save used to come back as both Planned units tables, which
    re-rendered every other box from the server's state - so names typed
    into three boxes and confirmed in the fourth came back as the names
    they had been. The answer is one cell."""
    _make_zip(config.stl_dl_path / "couchclamp.zip", {"model.stl": b"solid"})
    _make_zip(config.stl_dl_path / "spoolholder.zip", {"model.stl": b"solid"})
    csrf, planned = _precheck(client, config)
    by_name = {up.unit.display_name: up for up in planned}
    edited = by_name["couchclamp"].unit.unit_id
    untouched = by_name["spoolholder"].unit.unit_id

    resp = _set_name(client, edited, "Couch Clamp", csrf)

    assert resp.text.startswith(f'<div class="name-cell-wrap" id="{name_cell_id(edited)}">')
    assert 'value="Couch Clamp"' in resp.text
    assert untouched not in resp.text
    assert "<h4>Packs (" not in resp.text


def test_a_renamed_unit_stays_in_the_one_packs_table(client, config):
    """The two Planned units tables re-partitioned only on the next page
    load, a renamed unit sitting under "unpacked as-is" until then. They
    are one table, "Packs": the page as rendered again from the revised
    report has the new name in it and no section to move to."""
    _make_zip(config.stl_dl_path / "couchclamp.zip", {"model.stl": b"solid"})
    _make_zip(config.stl_dl_path / "leftalone.zip", {"model.stl": b"solid too"})
    csrf, planned = _precheck(client, config)
    moving = next(up for up in planned if up.unit.display_name == "couchclamp")

    _set_name(client, moving.unit.unit_id, "Couch Clamp", csrf)

    page = client.get("/admin/import").text
    assert "<h4>Packs (2)<span class=\"help\">" in page
    assert 'value="Couch Clamp"' in page
    assert "Planned units" not in page


def test_a_half_with_nothing_in_it_is_not_rendered_at_all(client, config):
    """Reported: "the sections should not be displayed if they have
    nothing to say"."""
    _make_zip(config.stl_dl_path / "couchclamp.zip", {"model.stl": b"solid"})
    csrf, planned = _precheck(client, config)

    _set_name(client, planned[0].unit.unit_id, "Couch Clamp", csrf)

    page = client.get("/admin/import").text
    assert "<h4>Packs (1)<span class=\"help\">" in page
    assert "Planned units" not in page
    # And the count it used to carry is still on the Summary, which is
    # where a count belongs: behind the (i) on the tab's line.
    assert '<span class="help-text pipeline-summary" id="pipeline-summary-prepare" role="tooltip">' in page
    assert "<tr><th>Planned</th><td>1</td></tr>" in page


def test_clearing_the_box_puts_the_automatic_name_back(client, config):
    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})
    csrf, planned = _precheck(client, config)
    unit_id = planned[0].unit.unit_id
    _set_name(client, unit_id, "Something Else", csrf)

    resp = _set_name(client, unit_id, "", csrf)

    assert 'value="couch clamp"' in resp.text
    assert "is-hand-set" not in resp.text
    assert name_overrides.load(config.config_path) == {}


def test_typing_the_automatic_name_stores_nothing(client, config):
    # Agreement is not an override - storing it would silently overrule a
    # later naming-rule change with a decision nobody remembers making.
    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})
    csrf, planned = _precheck(client, config)
    unit_id = planned[0].unit.unit_id

    _set_name(client, unit_id, "couch clamp", csrf)

    assert name_overrides.load(config.config_path) == {}


@pytest.mark.parametrize("bad", ["a/b", ".", "..", ".hidden", "_img_"])
def test_an_illegal_name_is_refused_with_the_typed_text_kept(client, config, bad):
    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})
    csrf, planned = _precheck(client, config)
    unit_id = planned[0].unit.unit_id

    resp = _set_name(client, unit_id, bad, csrf)

    # 200, not 4xx: htmx does not swap a 4xx, and a silently ignored
    # click is the worse failure.
    assert resp.status_code == 200
    assert "name-cell-error" in resp.text
    assert name_overrides.load(config.config_path) == {}


def test_a_name_another_unit_in_the_batch_is_taking_is_kept_and_flagged(client, config):
    # Decided: a name that is merely taken is stored like any other and
    # warned about, rather than refused. Typing it was deliberate; the
    # run is what acts on it, by skipping the unit.
    _make_zip(config.stl_dl_path / "first.zip", {"model.stl": b"solid"})
    _make_zip(config.stl_dl_path / "second.zip", {"model.stl": b"solid"})
    csrf, planned = _precheck(client, config)
    by_name = {up.unit.display_name: up for up in planned}
    unit_id = by_name["second"].unit.unit_id

    resp = _set_name(client, unit_id, "first", csrf)

    assert "name-cell-warning" in resp.text
    assert "is going to this folder too, so the run will skip this one" in resp.text
    assert name_overrides.load(config.config_path) == {unit_id: "first"}


def test_the_warning_survives_a_page_reload(client, config):
    # Recomputed per render rather than stored with the report: the
    # answer can change between the pre-check and the page load.
    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})
    csrf, planned = _precheck(client, config)
    _set_name(client, planned[0].unit.unit_id, "Couch Clamp", csrf)

    (config.stl_out_path / "_UNSORTED" / "Couch Clamp").mkdir(parents=True)

    assert "already a pack in _UNSORTED" in client.get("/admin/import").text


def test_a_name_already_in_the_library_is_kept_and_flagged(client, config):
    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})
    (config.stl_out_path / "_UNSORTED" / "Couch Clamp").mkdir(parents=True)
    csrf, planned = _precheck(client, config)
    unit_id = planned[0].unit.unit_id

    resp = _set_name(client, unit_id, "Couch Clamp", csrf)

    assert "already a pack in _UNSORTED" in resp.text
    assert "the run will skip this item" in resp.text
    assert name_overrides.load(config.config_path) == {unit_id: "Couch Clamp"}


def test_a_name_the_library_could_not_make_a_folder_from_is_still_refused(client, config):
    # The line between the two: "taken" is a fact about other packs and
    # the run can act on it; "a/b" is not a folder name at all, so there
    # is nothing to store and nothing for the run to do with it.
    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})
    csrf, planned = _precheck(client, config)

    resp = _set_name(client, planned[0].unit.unit_id, "a/b", csrf)

    assert "name-cell-error" in resp.text
    assert "name-cell-warning" not in resp.text
    assert name_overrides.load(config.config_path) == {}


def test_an_edit_without_a_precheck_behind_it_says_so(client, config):
    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)

    resp = _set_name(client, "no-such-unit", "Whatever", csrf)

    assert resp.status_code == 200
    assert "Press Prepare again" in resp.text


def test_an_edit_needs_a_csrf_token(client, config):
    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})
    _csrf, planned = _precheck(client, config)

    resp = _set_name(client, planned[0].unit.unit_id, "Anything", "not-the-token")

    assert resp.status_code == 403
    assert name_overrides.load(config.config_path) == {}


def test_a_viewer_cannot_rename_a_planned_unit(client, config):
    from omnichest3d import library_db
    from omnichest3d.webui.auth import hash_password

    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})
    _csrf, planned = _precheck(client, config)
    unit_id = planned[0].unit.unit_id

    conn = library_db.connect(config.config_path)
    user_id = library_db.add_user(conn, "viewer", role="viewer")
    library_db.set_user_password_hash(conn, user_id, hash_password("testpass123"))
    conn.close()
    client.cookies.delete("omnichest_session")
    viewer_csrf = _extract_csrf(client.get("/login").text)
    client.post(
        "/login",
        data={"display_name": "viewer", "password": "testpass123", "csrf_token": viewer_csrf},
        follow_redirects=False,
    )

    resp = _set_name(client, unit_id, "Anything", viewer_csrf)

    assert resp.status_code == 403
    assert name_overrides.load(config.config_path) == {}


def test_the_edited_name_is_what_the_run_actually_creates(client, config):
    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})
    csrf, planned = _precheck(client, config)
    _set_name(client, planned[0].unit.unit_id, "Couch Clamp Mk II", csrf)

    _trigger(client, "run", csrf)
    assert _wait_for_job(client).status == "succeeded"

    assert (config.stl_out_path / "_UNSORTED" / "Couch Clamp Mk II").is_dir()
    # Consumed: the archive it named has been deleted.
    assert name_overrides.load(config.config_path) == {}


def _csrf_tokens_on(page: str) -> set[str]:
    # `*` not `+`: an empty value is the failure this is looking for.
    return set(re.findall(r'name="csrf_token" value="([^"]*)"', page))


def test_the_report_and_the_page_agree_on_one_csrf_token(client, config):
    """The seam that makes the edits work at all - the report's forms are
    rendered separately from the page around them."""
    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})
    _csrf, _planned = _precheck(client, config)

    page = client.get("/admin/import").text

    tokens = _csrf_tokens_on(page)
    assert tokens == {client.cookies.get("omnichest_csrf")}
    assert "" not in tokens


def test_the_two_halves_agree_even_when_the_token_is_being_minted(client, config):
    """csrf_token_for mints a FRESH token when there is no cookie yet, so
    the page and the report have to be handed one token rather than each
    calling for their own - otherwise the first edit after a cookie-less
    load posts a token the browser was never given, and 403s."""
    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})
    _csrf, _planned = _precheck(client, config)
    client.cookies.delete("omnichest_csrf")

    resp = client.get("/admin/import")

    issued = resp.cookies["omnichest_csrf"]
    assert _csrf_tokens_on(resp.text) == {issued}


# --- the Run confirmation, the last thing before a name becomes a folder ---


# --- the same edits from a plain form submission, with JavaScript off ---


def test_a_plain_form_post_sets_the_name_and_redirects(client, config):
    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})
    csrf, planned = _precheck(client, config)
    unit_id = planned[0].unit.unit_id

    resp = _set_name(client, unit_id, "Couch Clamp Mk II", csrf, htmx=False)

    assert resp.status_code == 303
    assert resp.headers["location"] == "/admin/import"
    assert name_overrides.load(config.config_path) == {unit_id: "Couch Clamp Mk II"}
    assert 'value="Couch Clamp Mk II"' in client.get("/admin/import").text


def test_a_plain_form_refusal_comes_back_as_a_readable_page(client, config):
    # POST-redirect-GET, with the reason in the query string - the same
    # self-clearing trick ?busy= uses, so reloading after fixing the name
    # shows the box rather than the old error.
    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})
    csrf, planned = _precheck(client, config)
    unit_id = planned[0].unit.unit_id

    resp = _set_name(client, unit_id, "a/b", csrf, htmx=False)

    assert resp.status_code == 303
    page = client.get(resp.headers["location"]).text
    assert "cannot contain a slash" in page
    assert 'value="a/b"' in page
    # Nothing stored, and the error does not outlive the URL that carries it.
    assert name_overrides.load(config.config_path) == {}
    assert "cannot contain a slash" not in client.get("/admin/import").text


def test_the_reset_button_is_its_own_form_field(client, config):
    # It has to be: with both buttons in one form, the browser's
    # Enter-key submission would pick the first one and reset the name
    # the person had just typed.
    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})
    csrf, planned = _precheck(client, config)
    unit_id = planned[0].unit.unit_id
    _set_name(client, unit_id, "Something Else", csrf)

    # A reset carries the old value in new_name, exactly as the rendered
    # form does - the reset flag is what decides, not an empty box.
    resp = _set_name(client, unit_id, "Something Else", csrf, reset=True)

    assert name_overrides.load(config.config_path) == {}
    assert 'value="couch clamp"' in resp.text


def test_an_edit_replaces_the_naming_notes_and_keeps_the_others(client, config):
    # The chain's notes describe a name nobody is using any more, so they
    # go; a note about what the download holds is about something a name
    # cannot affect, so it stays. Rebuilding the whole list would mean
    # re-hashing the archive.
    _make_zip(config.stl_dl_path / "Triceratops_f85c8126fe.zip", {"model.stl": b"solid", "empty.txt": b""})
    csrf, planned = _precheck(client, config)
    assert planned[0].notes[0].startswith("Removed from the name: “")
    assert "1 empty file not compared." in planned[0].notes

    _set_name(client, planned[0].unit.unit_id, "Triceratops Skeleton", csrf)

    # Read off the page rather than the response: the response is one
    # cell now, and the notes live in the column beside it.
    page = client.get("/admin/import").text
    assert "Removed from the name: “" not in page
    assert "You typed this name." in page
    assert "1 empty file not compared." in page


def test_a_needs_attention_unit_cannot_be_renamed(client, config):
    # It has no destination to name yet. The pre-check offers no box for
    # one; this is the guard behind that.
    # A volume whose earlier parts have not arrived.
    (config.stl_dl_path / "single.part09.rar").write_bytes(b"x" * 10)
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _trigger(client, "precheck", csrf)
    job = _wait_for_job(client)
    blocked = [up for up in job.payload.unit_plans if up.outcome is UnitOutcome.NEEDS_ATTENTION]
    assert blocked

    resp = _set_name(client, blocked[0].unit.unit_id, "Anything", csrf)

    assert "Press Prepare again" in resp.text
    assert name_overrides.load(config.config_path) == {}


# --- A run hands its new models to the renderer ---


def _run_and_wait(client, config, csrf):
    _trigger(client, "run", csrf)
    return _wait_for_job(client)


def test_a_run_chains_the_thumbnail_backfill_and_says_so(client, config):
    """A run must not leave renderable models with no thumbnail and no
    recorded failure. It detects and renders the pack COVER itself on
    the reasoning that a finished run should not still be showing
    borrowed thumbnails - the model thumbnails were exactly the second
    button that reasoning rules out."""
    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)

    run_job = _run_and_wait(client, config, csrf)

    assert run_job.status == "succeeded"
    assert "Rendering 1 new thumbnail" in run_job.summary
    # The Import page's panel is gone: the library's tab draws them.
    assert 'see the <a href="/admin/libraries">Libraries</a> page.' in run_job.summary
    thumbnail_job = _wait_for_thumbnail_job(client)
    assert thumbnail_job.action == "thumbnail_backfill"
    assert thumbnail_job.status == "succeeded"


def test_the_switch_turns_the_chaining_off_and_says_what_is_pending(client, config):
    """Off still reports the number: an operator who turned the chaining
    off needs to know there is rendering to do more than anyone."""
    import dataclasses

    # get_config reads the app's own Config, so replacing it here is what
    # the environment variable does in production.
    client.app.state.config = dataclasses.replace(client.app.state.config, render_after_run=False)
    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)

    run_job = _run_and_wait(client, config, csrf)

    assert "1 model needs a thumbnail" in run_job.summary
    assert "rendering after a run is off in" in run_job.summary
    assert '<a href="/admin/settings">Settings</a>' in run_job.summary
    assert client.app.state.thumbnail_backfill_jobs.current is None


def test_the_switch_saved_on_the_settings_page_applies_to_the_next_run(client, config):
    """No restart: the server's Config still says on, the page says off,
    and the page wins."""
    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/settings").text)
    client.post("/admin/settings/render-after-run", data={"csrf_token": csrf, "value": "off"})
    assert client.app.state.config.render_after_run is True

    run_job = _run_and_wait(client, config, _extract_csrf(client.get("/admin/import").text))

    assert "rendering after a run is off in" in run_job.summary
    assert client.app.state.thumbnail_backfill_jobs.current is None


def test_a_run_that_accepted_nothing_chains_nothing(client, config):
    """No extracted unit, no new models, nothing to render - and the
    summary stays quiet rather than reporting whatever the library
    happened to be missing already."""
    (config.stl_dl_path / "loose_photo.png").write_bytes(b"x")
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)

    run_job = _run_and_wait(client, config, csrf)

    assert "Rendering" not in run_job.summary
    assert client.app.state.thumbnail_backfill_jobs.current is None


def test_a_backfill_already_running_is_left_to_reach_them(client, config, monkeypatch):
    """A backfill already in flight renders these models itself: it asks
    again when its list runs out (proven in test_thumbnailing's "filed
    while the backfill runs"). Saying so beats refusing, and beats
    queueing."""
    import threading

    from omnichest3d.webui import routes_admin_jobs

    gate = threading.Event()
    monkeypatch.setattr(
        routes_admin_jobs, "_run_thumbnail_backfill", lambda config, jobs, cancel: (gate.wait(5), "done")[1]
    )
    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _start_thumbnails(client)

    run_job = _run_and_wait(client, config, csrf)

    assert "The tool is already drawing thumbnails, and draws " in run_job.summary
    assert "backfill" not in run_job.summary
    gate.set()
    _wait_for_thumbnail_job(client)


# --- the Stop button ---


_SLOTS = [
    ("pipeline", "pipeline_jobs", "_run_action"),
    ("thumbnails", "thumbnail_backfill_jobs", "_run_thumbnail_backfill"),
    ("print-archive", "print_archive_jobs", "_run_print_archive_scan"),
]


def _hold(monkeypatch, target):
    """Replaces one job body with one that waits for its own stop signal,
    so the test can assert on a job that is genuinely mid-flight."""
    from omnichest3d.webui import routes_admin_jobs

    running = threading.Event()

    def held(*args, **kwargs):
        # **kwargs, so a keyword the real target grows - `acting_user_id`
        # did, when a run learned who its tags come from - is absorbed
        # here rather than turning every job test into a signature test.
        cancel = next((a for a in args if isinstance(a, threading.Event)), None)
        running.set()
        if cancel is not None:
            cancel.wait(5)
        return "stopped here"

    monkeypatch.setattr(routes_admin_jobs, target, held)
    return running


def _start(client, slot, csrf):
    if slot == "pipeline":
        return _trigger(client, "run", csrf)
    return client.post(
        {"thumbnails": "/admin/libraries/1/thumbnails/start",
         "print-archive": "/admin/print-archive/scan"}[slot],
        data={"csrf_token": csrf},
        follow_redirects=False,
    )


@pytest.mark.parametrize("slot,attr,target", _SLOTS)
def test_stop_ends_the_job_in_every_slot(client, config, monkeypatch, slot, attr, target):
    """One route for all four, because every slot cancels the same way."""
    running = _hold(monkeypatch, target)
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _start(client, slot, csrf)
    assert running.wait(5)

    stop = client.post(f"/admin/jobs/{slot}/cancel", data={"csrf_token": csrf}, follow_redirects=False)

    assert stop.status_code == 303
    assert stop.headers["location"] == ("/prints" if slot == "print-archive" else "/admin/import")
    jobs = getattr(client.app.state, attr)
    deadline = time.time() + 5
    while time.time() < deadline and jobs.current.status == "running":
        time.sleep(0.02)
    assert jobs.current.status == "cancelled"
    assert jobs.current.summary == "stopped here"


def test_the_panel_offers_stop_only_while_a_job_is_running(client, config, monkeypatch):
    """Inside the polled partial, so it disappears on its own the moment
    the job finishes and there is never a Stop to press on a job that has
    none."""
    running = _hold(monkeypatch, "_run_action")
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)

    assert "/admin/jobs/pipeline/cancel" not in client.get("/admin/import").text

    _trigger(client, "run", csrf)
    assert running.wait(5)
    assert "/admin/jobs/pipeline/cancel" in client.get("/admin/import").text

    client.post("/admin/jobs/pipeline/cancel", data={"csrf_token": csrf})
    _wait_for_job(client)
    assert "/admin/jobs/pipeline/cancel" not in client.get("/admin/import").text


def test_a_stop_that_has_not_landed_yet_says_so_instead_of_offering_stop_again(client, config, monkeypatch):
    """A job stops BETWEEN items, so the press and the stop are not the
    same moment - two minutes apart on the largest real archive. Saying
    so is what stops a second press, and then a third."""
    from omnichest3d.webui import routes_admin_jobs

    running = threading.Event()
    release = threading.Event()

    def held(*_args, **_kwargs):
        running.set()
        release.wait(5)
        return "done"

    monkeypatch.setattr(routes_admin_jobs, "_run_action", held)
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _trigger(client, "run", csrf)
    assert running.wait(5)

    client.post("/admin/jobs/pipeline/cancel", data={"csrf_token": csrf})
    page = client.get("/admin/import").text

    assert "Stopping" in page
    assert "finishes the one it is on" in page
    assert 'class="job-stop"' not in page
    release.set()
    _wait_for_job(client)


def test_stopping_needs_an_admin_and_the_csrf_token(client, config, monkeypatch):
    running = _hold(monkeypatch, "_run_action")
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _trigger(client, "run", csrf)
    assert running.wait(5)

    assert client.post("/admin/jobs/pipeline/cancel", data={"csrf_token": "wrong"}).status_code == 403
    assert client.app.state.pipeline_jobs.current.status == "running"

    client.post("/admin/jobs/pipeline/cancel", data={"csrf_token": csrf})
    _wait_for_job(client)


def test_stopping_an_unknown_slot_is_a_404(client, config):
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)

    r = client.post("/admin/jobs/nonsense/cancel", data={"csrf_token": csrf})

    assert r.status_code == 404


def test_a_stale_stop_is_not_an_error(client, config):
    """The panel polls every three seconds, so there is always a window
    in which the job finished before the press landed. The redirect shows
    a dashboard whose panel says it is done, which is the true answer."""
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)

    r = client.post("/admin/jobs/pipeline/cancel", data={"csrf_token": csrf}, follow_redirects=False)

    assert r.status_code == 303
    assert r.headers["location"] == "/admin/import"


def test_the_busy_notice_names_the_stop_button(client, config, monkeypatch):
    """The item's headline complaint: Restart is refused while a job is
    in flight, and the refusal used to say "wait for it to finish" over a
    job that can be six days long."""
    # A pre-check, not the thumbnail backfill: that one resumes after a
    # restart, and does not refuse it.
    running = _hold(monkeypatch, "_run_action")
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _trigger(client, "precheck", csrf)
    assert running.wait(5)

    refused = client.get("/admin/restart/confirm", follow_redirects=False)
    assert refused.headers["location"] == "/admin/import" and said_by(refused) == {"busy": "pipeline"}
    page = visit(client, "/admin/import", busy="pipeline").text
    assert "press Stop on its panel below" in page

    client.post("/admin/jobs/pipeline/cancel", data={"csrf_token": csrf})
    _wait_for_job(client)


def test_a_cancelled_job_still_shows_its_summary(client, config, monkeypatch):
    """It returned normally and its counts are real - the panel would
    otherwise show the word "cancelled" and nothing about what was done."""
    running = _hold(monkeypatch, "_run_print_archive_scan")
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/prints").text)
    client.post("/admin/print-archive/scan", data={"csrf_token": csrf}, follow_redirects=False)
    assert running.wait(5)

    client.post("/admin/jobs/print-archive/cancel", data={"csrf_token": csrf})
    deadline = time.time() + 5
    jobs = client.app.state.print_archive_jobs
    while time.time() < deadline and jobs.current.status == "running":
        time.sleep(0.02)

    # What is running lists it stopped, with what it said.
    panel = client.get("/activity/panel").text
    assert 'class="activity-row activity-stopped"' in panel
    assert "stopped here" in panel


# --- the library lock ---


def _lock(client):
    return client.app.state.library_lock


def test_a_run_is_refused_while_a_folder_move_holds_the_library(client, config, monkeypatch):
    """The other direction, which is the one with no slot behind it: a
    merge is a REQUEST, so there is no job to check - only the lock."""
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _lock(client).take("a pack merge")

    refused = _trigger(client, "run", csrf)

    assert refused.headers["location"] == "/admin/import/run" and said_by(refused) == {"busy": "library"}
    assert client.app.state.pipeline_jobs.current.action == "precheck"
    page = visit(client, "/admin/import/run", busy="library").text
    assert "a pack merge" in page
    assert "nothing was changed" in page.lower()


def test_the_library_notice_clears_itself_once_the_move_finishes(client, config):
    """Same self-clearing trick as the four slot notices: reloading a
    stale ?busy= URL after the holder let go shows nothing, with no flash
    storage and no JavaScript."""
    _login_as_admin(client)
    _lock(client).take("a pack merge")
    assert "a pack merge" in visit(client, "/admin/import", busy="library").text

    _lock(client).release("a pack merge")

    assert "a pack merge" not in visit(client, "/admin/import", busy="library").text


def test_a_pre_check_is_not_refused_by_the_library_lock(client, config, monkeypatch):
    """It reads stl_dl and the database and writes nothing under stl_out,
    so holding the lock through one would refuse a rename for a scan that
    could not collide with it."""
    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _lock(client).take("a pack rename")

    accepted = _trigger(client, "precheck", csrf)

    assert accepted.headers["location"] == "/admin/import/prepare"
    assert _wait_for_job(client).status == "succeeded"
    # And it neither took the lock nor gave away the one it did not take.
    assert _lock(client).holder == "a pack rename"


def test_a_run_holds_the_library_while_it_runs(client, config, monkeypatch):
    running = _hold(monkeypatch, "_run_action")
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)

    _trigger(client, "run", csrf)
    assert running.wait(5)
    assert _lock(client).holder == "a run"

    client.post("/admin/jobs/pipeline/cancel", data={"csrf_token": csrf})
    _wait_for_job(client)
    assert _lock(client).holder is None


def test_a_failed_job_still_gives_the_library_back(client, config, monkeypatch):
    """Released in a finally, because the alternative is a library locked
    for the life of the process by one traceback."""
    from omnichest3d.webui import routes_admin_jobs

    def explode(*_args):
        raise RuntimeError("the run fell over")

    monkeypatch.setattr(routes_admin_jobs, "_run_action", explode)
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)

    _trigger(client, "run", csrf)

    assert _wait_for_job(client).status == "failed"
    assert _lock(client).holder is None


def test_a_click_refused_by_a_busy_slot_gives_the_library_back(client, config, monkeypatch):
    """The one path where no worker is ever started, so no worker can
    release it: the lock is taken before the slot is claimed, and a
    second Run arriving while the first is in flight has to hand back the
    lock it briefly held."""
    running = _hold(monkeypatch, "_run_action")
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _trigger(client, "run", csrf)
    assert running.wait(5)

    second = _trigger(client, "run", csrf)

    assert second.headers["location"] == "/admin/import/run" and said_by(second) == {"busy": "pipeline"}
    # Still the FIRST run's, not released by the refused second click and
    # not overwritten by it either.
    assert _lock(client).holder == "a run"

    client.post("/admin/jobs/pipeline/cancel", data={"csrf_token": csrf})
    _wait_for_job(client)
    assert _lock(client).holder is None


def test_the_backfills_never_take_the_library_lock(client, config, monkeypatch):
    """They read model files and write database rows. A pack that moves
    under a render fails that render, and the next pass picks it up -
    which is not worth refusing a six-day job for."""
    running = _hold(monkeypatch, "_run_thumbnail_backfill")
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _lock(client).take("a pack merge")

    accepted = _start_thumbnails(client)

    assert accepted.headers["location"] == "/admin/libraries?library=1"
    assert running.wait(5)
    assert _lock(client).holder == "a pack merge"

    client.post("/admin/jobs/thumbnails/cancel", data={"csrf_token": csrf})
    _wait_for_thumbnail_job(client)


# --- saying several archives are one pack, straight from the pre-check ---


def _set_pack_set(client, unit_id, name, csrf, *, htmx=True, reset=False):
    data = {"csrf_token": csrf, "pack_set": name}
    if reset:
        data["reset"] = "1"
    return client.post(
        f"/admin/import/units/{unit_id}/pack-set",
        data=data,
        headers={"HX-Request": "true"} if htmx else {},
        follow_redirects=False,
    )


def _rename_pack_set(client, old, new, csrf, *, htmx=True):
    return client.post(
        "/admin/import/pack-sets/rename",
        data={"csrf_token": csrf, "old_name": old, "new_name": new},
        headers={"HX-Request": "true"} if htmx else {},
        follow_redirects=False,
    )


def _two_archives(config):
    _make_zip(config.stl_dl_path / "Skellion Bust.zip", {"model.stl": b"solid"})
    _make_zip(config.stl_dl_path / "Skellion Renders.zip", {"render.jpg": b"jpeg"})


def test_two_archives_given_one_pack_set_name_are_one_pack(client, config):
    _two_archives(config)
    csrf, planned = _precheck(client, config)

    for up in planned:
        resp = _set_pack_set(client, up.unit.unit_id, "Skellion", csrf)
        assert resp.status_code == 200

    assert set(pack_sets.load(config.config_path).values()) == {"Skellion"}
    # And the pre-check that a run does agrees: one set, ready to build.
    (formed,) = run_dry_run(config).pack_sets
    assert formed.name == "Skellion"
    assert formed.ready is True


def test_the_edit_answers_with_its_own_cell_and_the_sets_section(client, config):
    """When no row changes section: a third archive joining a set that is
    ready already."""
    _two_archives(config)
    _make_zip(config.stl_dl_path / "Skellion Base.zip", {"base.stl": b"solid"})
    csrf, planned = _precheck(client, config)
    by_name = {up.unit.display_name: up.unit.unit_id for up in planned}
    _set_pack_set(client, by_name["Skellion Bust"], "Skellion", csrf)
    _set_pack_set(client, by_name["Skellion Renders"], "Skellion", csrf)
    unit_id = by_name["Skellion Base"]

    resp = _set_pack_set(client, unit_id, "Skellion", csrf)

    assert "HX-Retarget" not in resp.headers

    # Its own cell, so nothing else on the page is re-rendered...
    assert f'id="{pack_set_cell_id(unit_id)}"' in resp.text
    assert 'value="Skellion"' in resp.text
    # ...and the section out of band, because a pack set is a statement
    # about the other rows too.
    assert 'id="pack-sets" hx-swap-oob="true"' in resp.text
    assert "<h4>Pack sets (" in resp.text


def _attention_part(html):
    """The Attention required table of a report, or "" when it has none."""
    if "<h4>Attention required" not in html:
        return ""
    return html.split("<h4>Attention required", 1)[1].split("</table>", 1)[0]


def _packs_part(html):
    """The Packs table and the Pack sets section after it."""
    return html.split("<h4>Packs", 1)[1]


def test_a_lone_member_moves_to_attention_required_and_back_when_a_second_joins(client, config):
    """A second download typed into a set of one must not leave the
    first under Attention required while the Pack sets section says the
    set is ready. The page shows what Run would do, both ways, by
    drawing the whole report again whenever a row changes section."""
    _two_archives(config)
    csrf, planned = _precheck(client, config)
    first, second = planned[0].unit.unit_id, planned[1].unit.unit_id

    alone = _set_pack_set(client, first, "Skellion", csrf)

    assert alone.headers["HX-Retarget"] == "#precheck-report"
    assert alone.headers["HX-Reswap"] == "outerHTML"
    assert alone.text.startswith('<div id="precheck-report" hx-headers="{&quot;X-Report-Moves&quot;: &quot;1&quot;}">')
    attention = _attention_part(alone.text)
    assert pack_set_cell_id(first) in attention
    assert "Incomplete pack set" in attention
    assert "A pack set must contain at least two packs." in attention
    assert "needs at least two archives" not in alone.text

    together = _set_pack_set(client, second, "Skellion", csrf)

    assert together.headers["HX-Retarget"] == "#precheck-report"
    assert _attention_part(together.text) == ""
    assert pack_set_cell_id(first) in _packs_part(together.text)
    assert "Ready: the run will build this pack" in together.text
    job = _wait_for_job(client)
    assert all(up.outcome is UnitOutcome.PLANNED for up in job.payload.unit_plans)
    assert job.payload.summary.needs_attention_count == 0


def test_a_file_no_pack_set_can_use_is_refused_in_the_box(client, config):
    """A `.log` can never become a pack and can never become a cover, so
    a set holding one is held by a fact that will not change. Refused
    where it is typed rather than stored and reported: the operator is
    looking at exactly one place at that moment, and the alternative is
    what produced four real archives held on every run with nothing to
    do about it.
    """
    _make_zip(config.stl_dl_path / "Skellion Bust.zip", {"model.stl": b"solid"})
    (config.stl_dl_path / "notes.log").write_bytes(b"a log file")
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _trigger(client, "precheck", csrf)
    job = _wait_for_job(client)
    stuck = next(up for up in job.payload.unit_plans if up.unit.display_name == "notes.log")

    resp = _set_pack_set(client, stuck.unit.unit_id, "Skellion", csrf)

    assert "only an archive or a cover image can be in a pack set" in resp.text
    assert pack_sets.load(config.config_path) == {}


def test_an_edit_from_a_page_that_missed_a_move_gets_the_whole_report(client, config):
    """Enter in a box fires its change and its submit, and htmx keeps the
    answer to the second. The first moved the row; the second, from the
    same page, moved nothing, and answered with only its cell left the
    row where the page had it (the browser test)."""
    _two_archives(config)
    csrf, planned = _precheck(client, config)
    first = planned[0].unit.unit_id
    drawn = {"HX-Request": "true", "X-Report-Moves": "0"}

    def post():
        return client.post(
            f"/admin/import/units/{first}/pack-set",
            data={"csrf_token": csrf, "pack_set": "Skellion"},
            headers=drawn,
            follow_redirects=False,
        )

    assert post().headers["HX-Retarget"] == "#precheck-report"
    again = post()

    assert again.headers["HX-Retarget"] == "#precheck-report"
    assert "Incomplete pack set" in _attention_part(again.text)
    # From a page drawn after the move, the cell alone is the answer.
    drawn["X-Report-Moves"] = "1"
    assert "HX-Retarget" not in post().headers


def test_the_last_archive_left_in_a_set_moves_to_attention_required(client, config):
    """The other direction: leaving a set of two leaves the one still in
    it alone, and the run would hold it."""
    _two_archives(config)
    csrf, planned = _precheck(client, config)
    first, second = planned[0].unit.unit_id, planned[1].unit.unit_id
    _set_pack_set(client, first, "Skellion", csrf)
    _set_pack_set(client, second, "Skellion", csrf)

    resp = _set_pack_set(client, second, "", csrf)

    assert resp.headers["HX-Retarget"] == "#precheck-report"
    attention = _attention_part(resp.text)
    assert pack_set_cell_id(first) in attention
    assert pack_set_cell_id(second) not in attention
    assert "A pack set must contain at least two packs." in attention
    job = _wait_for_job(client)
    assert job.payload.summary.needs_attention_count == 1


def test_renaming_a_set_onto_another_frees_both_halves(client, config):
    """Joining two sets of one by renaming one onto the other makes a set
    of two, and both downloads leave Attention required."""
    _two_archives(config)
    csrf, planned = _precheck(client, config)
    first, second = planned[0].unit.unit_id, planned[1].unit.unit_id
    _set_pack_set(client, first, "Skellion", csrf)
    _set_pack_set(client, second, "Skeletr", csrf)

    resp = _rename_pack_set(client, "Skeletr", "Skellion", csrf)

    assert resp.headers["HX-Retarget"] == "#precheck-report"
    assert _attention_part(resp.text) == ""
    job = _wait_for_job(client)
    assert all(up.outcome is UnitOutcome.PLANNED for up in job.payload.unit_plans)


def test_only_the_rows_that_changed_come_back(client, config):
    """An archive with nothing to do with the set being edited is not
    re-rendered while no row changes section - the whole reason an edit
    swaps one cell is that a box somebody is typing into must not be
    replaced underneath them."""
    _two_archives(config)
    _make_zip(config.stl_dl_path / "Skellion Base.zip", {"base.stl": b"solid"})
    _make_zip(config.stl_dl_path / "Unrelated.zip", {"model.stl": b"solid"})
    csrf, planned = _precheck(client, config)
    by_name = {up.unit.display_name: up.unit.unit_id for up in planned}
    _set_pack_set(client, by_name["Skellion Bust"], "Skellion", csrf)
    _set_pack_set(client, by_name["Skellion Renders"], "Skellion", csrf)

    resp = _set_pack_set(client, by_name["Skellion Base"], "Skellion", csrf)

    assert "HX-Retarget" not in resp.headers
    assert pack_set_cell_id(by_name["Unrelated"]) not in resp.text


def test_an_illegal_pack_set_name_is_refused_and_keeps_what_was_typed(client, config):
    _two_archives(config)
    csrf, planned = _precheck(client, config)
    unit_id = planned[0].unit.unit_id

    resp = _set_pack_set(client, unit_id, "../../etc", csrf)

    assert resp.status_code == 200
    assert "cannot contain a slash" in resp.text
    assert 'value="../../etc"' in resp.text
    assert pack_sets.load(config.config_path) == {}


def test_an_empty_box_takes_the_archive_out_of_its_set(client, config):
    _two_archives(config)
    csrf, planned = _precheck(client, config)
    unit_id = planned[0].unit.unit_id
    _set_pack_set(client, unit_id, "Skellion", csrf)

    _set_pack_set(client, unit_id, "", csrf)

    assert pack_sets.load(config.config_path) == {}


def test_the_reset_button_does_the_same(client, config):
    _two_archives(config)
    csrf, planned = _precheck(client, config)
    unit_id = planned[0].unit.unit_id
    _set_pack_set(client, unit_id, "Skellion", csrf)

    resp = _set_pack_set(client, unit_id, "Skellion", csrf, reset=True)

    assert resp.status_code == 200
    assert pack_sets.load(config.config_path) == {}


def test_the_pack_set_survives_a_page_reload(client, config):
    _two_archives(config)
    csrf, planned = _precheck(client, config)
    for up in planned:
        _set_pack_set(client, up.unit.unit_id, "Skellion", csrf)

    dashboard = client.get("/admin/import")

    assert "Pack sets (1)" in dashboard.text
    assert "Ready: the run will build this pack" in dashboard.text
    assert '<option value="Skellion"></option>' in dashboard.text


def test_a_plain_form_post_redirects_and_carries_a_refusal_in_the_url(client, config):
    _two_archives(config)
    csrf, planned = _precheck(client, config)
    unit_id = planned[0].unit.unit_id

    ok = _set_pack_set(client, unit_id, "Skellion", csrf, htmx=False)
    assert ok.status_code == 303
    assert ok.headers["location"] == "/admin/import"

    bad = _set_pack_set(client, unit_id, ".hidden", csrf, htmx=False)
    assert bad.status_code == 303
    assert "set_error" in said_by(bad)
    # And the dashboard renders that refusal back into the box.
    page = client.get(bad.headers["location"])
    assert "cannot start with a dot" in page.text
    assert 'value=".hidden"' in page.text


def test_an_edit_with_no_pre_check_behind_it_says_so_in_the_cell(client, config):
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)

    resp = _set_pack_set(client, "no-such-unit", "Skellion", csrf)

    assert resp.status_code == 200
    assert "Press Prepare again to edit pack sets" in resp.text


def test_renaming_a_set_moves_every_member_at_once(client, config):
    _two_archives(config)
    csrf, planned = _precheck(client, config)
    for up in planned:
        _set_pack_set(client, up.unit.unit_id, "Skelator", csrf)

    resp = _rename_pack_set(client, "Skelator", "Skellion", csrf)

    assert resp.status_code == 200
    assert set(pack_sets.load(config.config_path).values()) == {"Skellion"}
    # Every member's box comes back out of band: one still showing the
    # old name would put itself back under it the next time it was left.
    for up in planned:
        assert f'id="{pack_set_cell_id(up.unit.unit_id)}" hx-swap-oob="true"' in resp.text
    assert resp.text.count('value="Skellion"') >= len(planned)


def test_renaming_a_set_onto_an_illegal_name_says_so_and_changes_nothing(client, config):
    _two_archives(config)
    csrf, planned = _precheck(client, config)
    for up in planned:
        _set_pack_set(client, up.unit.unit_id, "Skellion", csrf)

    resp = _rename_pack_set(client, "Skellion", "_img_", csrf)

    assert "a name the tool reserves" in resp.text
    assert set(pack_sets.load(config.config_path).values()) == {"Skellion"}


def test_the_pack_set_column_is_on_the_needs_attention_tables_too(client, config):
    """Required by the hold rule: a set can only be arranged in advance
    if the archive that is still downloading can be joined to it."""
    _make_zip(config.stl_dl_path / "ready.zip", {"model.stl": b"solid"})
    (config.stl_dl_path / "arriving.zip").write_bytes(b"not a finished zip yet")
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _trigger(client, "precheck", csrf)
    job = _wait_for_job(client)
    arriving = next(
        up for up in job.payload.unit_plans if up.outcome is not UnitOutcome.PLANNED
    )

    dashboard = client.get("/admin/import")
    assert f'id="{pack_set_cell_id(arriving.unit.unit_id)}"' in dashboard.text

    resp = _set_pack_set(client, arriving.unit.unit_id, "Skellion", csrf)
    assert resp.status_code == 200
    assert pack_sets.load(config.config_path) == {arriving.unit.unit_id: "Skellion"}


# --- print archive scan (architecture.md, "The print archive") ---


def _wait_for_print_archive_job(client, timeout=5.0):
    deadline = time.time() + timeout
    jobs = client.app.state.print_archive_jobs
    while time.time() < deadline:
        if jobs.current is not None and jobs.current.status != "running":
            return jobs.current
        time.sleep(0.02)
    raise AssertionError("print archive scan did not finish in time")


_GCODE = (
    "; generated by PrusaSlicer 2.8.1+win64 on 2024-11-04 at 08:36:25 UTC\n"
    ";LAYER_CHANGE\n;Z:0.4\nG1 X1 Y1 E1\n;LAYER_CHANGE\n;Z:0.6\n"
    "; printing object VaseV914.stl id:0 copy 0\n"
    "; estimated printing time (normal mode) = 3h 46m 35s\n"
    "; prusaslicer_config = begin\n"
    "; printer_settings_id = RatRig V-Core-3-500 - 0.6mm Nozzle\n"
    "; filament_type = PETG\n"
    "; prusaslicer_config = end\n"
)


def _gcode(directory, name="vase.gcode"):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(_GCODE)
    return directory / name


@pytest.fixture
def archive_client(tmp_path):
    """A dashboard whose config points at a real print archive."""
    import dataclasses

    config = dataclasses.replace(_config(tmp_path), print_archive_paths=(tmp_path / "prints",))
    _gcode(tmp_path / "prints" / "Vases")
    with TestClient(create_app(config)) as c:
        yield c, config


def test_the_prints_page_offers_the_scan_and_the_import_page_does_not(archive_client):
    """On the Prints page's heading row, and its (?) says where it
    reads."""
    client, config = archive_client
    _login_as_admin(client)

    page = client.get("/prints").text
    head = page.split('<div class="page-head">', 1)[1].split("</div>", 1)[0]
    assert 'action="/admin/print-archive/scan"' in head
    assert str(config.print_archive_paths[0]) in head
    import_page = client.get("/admin/import").text
    assert "/admin/print-archive/scan" not in import_page
    assert "Print Archive Scan" not in import_page


def test_the_button_reads_the_archive_and_returns_to_prints(archive_client):
    client, config = archive_client
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/prints").text)

    posted = client.post("/admin/print-archive/scan", data={"csrf_token": csrf}, follow_redirects=False)

    assert posted.status_code == 303 and posted.headers["location"] == "/prints"
    job = _wait_for_print_archive_job(client)
    assert job.status == "succeeded"
    assert "Read 1 print job of 1 found" in job.summary
    conn = library_db.connect(config.config_path)
    assert _print_job_count(conn) == 1


def test_the_button_says_scan_until_a_print_is_listed_then_refresh(archive_client):
    """Two labels: *Scan for prints* while the page lists no print,
    *Refresh print archive* once it lists one."""
    client, _ = archive_client
    _login_as_admin(client)
    first = client.get("/prints").text
    assert ">Scan for prints</button>" in first
    assert "The print archive has not been scanned yet this session." in first

    client.post("/admin/print-archive/scan", data={"csrf_token": _extract_csrf(first)}, follow_redirects=False)
    _wait_for_print_archive_job(client)

    after = client.get("/prints").text
    assert ">Refresh print archive</button>" in after
    assert "Scan for prints</button>" not in after
    assert "has not been scanned yet this session" not in after


def test_the_scan_panel_draws_the_prepare_line_with_its_summary(archive_client):
    """The Prepare tab's line: *Done.*, the items and their bar, the log
    under a click, and the counts behind the (i)."""
    client, _ = archive_client
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/prints").text)
    client.post("/admin/print-archive/scan", data={"csrf_token": csrf}, follow_redirects=False)
    _wait_for_print_archive_job(client)

    page = client.get("/prints").text
    panel = page.split('id="print-archive-job-status"', 1)[1]
    assert page.index('class="meta"') < page.index('id="print-archive-job-status"'), "under the totals line"
    assert '<span class="pipeline-state">Done.</span>' in panel
    assert "Items: 1/1" in panel and 'class="items-bar"' in panel
    assert '<details class="pipeline-lines" id="pipeline-log-print-archive">' in panel
    assert 'id="pipeline-summary-print-archive"' in panel
    assert "<tr><th>Found</th><td>1</td></tr>" in panel and "<tr><th>Read</th><td>1</td></tr>" in panel


def test_the_scan_panel_polls_only_while_it_runs(archive_client):
    client, _ = archive_client
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/prints").text)
    client.post("/admin/print-archive/scan", data={"csrf_token": csrf}, follow_redirects=False)
    _wait_for_print_archive_job(client)

    panel = client.get("/admin/print-archive/scan/status", headers={"HX-Request": "true"})

    assert "print-archive-job-status" in panel.text
    assert "hx-trigger" not in panel.text, "a finished job must stop polling"
    # Its last redraw enables the button again, and has the page load
    # again, since the scan read a print the list does not show yet.
    assert 'id="print-archive-actions" hx-swap-oob="true"' in panel.text
    assert panel.headers.get("HX-Refresh") == "true"


def test_a_scan_that_changed_nothing_leaves_the_page_as_it_is(archive_client):
    client, _ = archive_client
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/prints").text)
    for _ in range(2):
        client.post("/admin/print-archive/scan", data={"csrf_token": csrf}, follow_redirects=False)
        _wait_for_print_archive_job(client)

    panel = client.get("/admin/print-archive/scan/status", headers={"HX-Request": "true"})

    assert "HX-Refresh" not in panel.headers, "every file unchanged: nothing new to list"


def test_a_scan_that_finds_nothing_says_where_it_looked_under_its_line(client, config):
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/prints").text)
    client.post("/admin/print-archive/scan", data={"csrf_token": csrf}, follow_redirects=False)
    _wait_for_print_archive_job(client)

    page = client.get("/prints").text

    assert f"files under {config.stl_out_path}." in page
    assert "add their folder to the print folders on Admin → Settings" in page


def test_a_second_click_while_it_runs_is_refused_and_says_so(archive_client, monkeypatch):
    client, _ = archive_client
    _login_as_admin(client)
    started = threading.Event()
    release = threading.Event()

    def _slow(config, on_progress=None, *, cancel=None):
        started.set()
        release.wait(5.0)
        from omnichest3d.execution.print_archive import PrintArchiveResult

        return PrintArchiveResult()

    monkeypatch.setattr("omnichest3d.webui.routes_admin_jobs.scan_print_archive", _slow)
    csrf = _extract_csrf(client.get("/prints").text)
    client.post("/admin/print-archive/scan", data={"csrf_token": csrf}, follow_redirects=False)
    assert started.wait(5.0)
    try:
        # Greyed while it runs, and refused all the same for a press from
        # a page drawn before.
        running = client.get("/prints").text
        assert 'disabled title="Wait for the scan to finish."' in running
        assert '<span class="pipeline-state">Processing…</span>' in running
        again = client.post("/admin/print-archive/scan", data={"csrf_token": csrf}, follow_redirects=False)
        assert again.headers["location"] == "/prints" and said_by(again) == {"busy": "print-archive"}
        assert "Reading the print archive is already running." in visit(client, "/prints", busy="print-archive").text
    finally:
        release.set()
    _wait_for_print_archive_job(client)


def test_a_running_scan_can_be_stopped_from_its_own_panel(archive_client, monkeypatch):
    """One Stop route for every slot, so the new panel needs no route of
    its own - but the slot name has to be registered or Stop 404s."""
    client, _ = archive_client
    _login_as_admin(client)
    started = threading.Event()
    cancelled = threading.Event()

    def _watches_cancel(config, on_progress=None, *, cancel=None):
        started.set()
        for _ in range(500):
            if cancel is not None and cancel.is_set():
                cancelled.set()
                break
            time.sleep(0.01)
        from omnichest3d.execution.print_archive import PrintArchiveResult

        return PrintArchiveResult()

    monkeypatch.setattr("omnichest3d.webui.routes_admin_jobs.scan_print_archive", _watches_cancel)
    csrf = _extract_csrf(client.get("/prints").text)
    client.post("/admin/print-archive/scan", data={"csrf_token": csrf}, follow_redirects=False)
    assert started.wait(5.0)
    assert 'action="/admin/jobs/print-archive/cancel"' in client.get("/prints").text

    stopped = client.post("/admin/jobs/print-archive/cancel", data={"csrf_token": csrf}, follow_redirects=False)

    assert stopped.status_code == 303 and stopped.headers["location"] == "/prints"
    assert cancelled.wait(5.0)
    _wait_for_print_archive_job(client)


def test_a_running_scan_refuses_a_restart(archive_client, monkeypatch):
    """A restart would lose it, so every slot has to be visible to the
    restart guard - a new one that is not would be silently killable."""
    client, _ = archive_client
    _login_as_admin(client)
    started = threading.Event()
    release = threading.Event()

    def _slow(config, on_progress=None, *, cancel=None):
        started.set()
        release.wait(5.0)
        from omnichest3d.execution.print_archive import PrintArchiveResult

        return PrintArchiveResult()

    monkeypatch.setattr("omnichest3d.webui.routes_admin_jobs.scan_print_archive", _slow)
    csrf = _extract_csrf(client.get("/prints").text)
    client.post("/admin/print-archive/scan", data={"csrf_token": csrf}, follow_redirects=False)
    assert started.wait(5.0)
    try:
        # To the page with its panel, whose notice points to its Stop below.
        refused = client.get("/admin/restart/confirm", follow_redirects=False)
        assert refused.headers["location"] == "/prints" and said_by(refused) == {"busy": "print-archive"}
    finally:
        release.set()
    _wait_for_print_archive_job(client)


def test_with_nothing_configured_the_scan_reads_the_library_itself(client, config):
    """Unset means `stl_out`, not "nowhere": plenty of people keep a
    pack's `.gcode` in the pack."""
    _gcode(config.stl_out_path / "_UNSORTED" / "Cool Pack")
    _login_as_admin(client)
    page = client.get("/prints").text
    assert str(config.stl_out_path) in page
    assert "add the folder under Printers" in page, "the way to move it still has to be named"

    csrf = _extract_csrf(page)
    client.post("/admin/print-archive/scan", data={"csrf_token": csrf}, follow_redirects=False)

    job = _wait_for_print_archive_job(client)
    assert job.status == "succeeded"
    assert "Read 1 print job of 1 found" in job.summary


def test_an_empty_library_says_where_it_looked(client, config):
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)

    client.post("/admin/print-archive/scan", data={"csrf_token": csrf}, follow_redirects=False)

    job = _wait_for_print_archive_job(client)
    assert str(config.stl_out_path) in job.summary
    assert "the print folders on Admin → Settings" in job.summary


def test_the_scan_needs_a_csrf_token(archive_client):
    client, _ = archive_client
    _login_as_admin(client)

    assert client.post("/admin/print-archive/scan", data={"csrf_token": "wrong"}).status_code == 403


def test_the_scan_is_admin_only(archive_client):
    client, _ = archive_client

    assert client.get("/admin/print-archive/scan/status", follow_redirects=False).status_code in (302, 303, 401, 403)


def test_the_running_scan_panel_is_the_redraw_s_with_its_own_id(archive_client, monkeypatch):
    """The panel drawn running: its own id, the redraw's marker and its
    own poll, as polled writes them - the template test above cannot see
    a typo'd id that Jinja renders happily
    - and the Prepare tab's line, with no script of its own."""
    client, _ = archive_client
    _login_as_admin(client)
    started = threading.Event()
    release = threading.Event()

    def _slow(config, on_progress=None, *, cancel=None):
        started.set()
        release.wait(5.0)
        from omnichest3d.execution.print_archive import PrintArchiveResult

        return PrintArchiveResult()

    monkeypatch.setattr("omnichest3d.webui.routes_admin_jobs.scan_print_archive", _slow)
    csrf = _extract_csrf(client.get("/prints").text)
    client.post("/admin/print-archive/scan", data={"csrf_token": csrf}, follow_redirects=False)
    assert started.wait(5.0)
    try:
        panel = client.get("/admin/print-archive/scan/status").text
    finally:
        release.set()
    _wait_for_print_archive_job(client)

    assert panel.lstrip().startswith(
        '<div id="print-archive-job-status" data-redraw="changed" hx-get="/admin/print-archive/scan/status"'
        ' hx-trigger="every 3s" hx-target="this" hx-swap="outerHTML">'
    )
    assert '<span class="pipeline-state">Processing…</span>' in panel and "Items: counting…" in panel
    assert "<script" not in panel


# --- a run reads its packs' print files ---


def _wait_for_print_archive_action(client, action, timeout=5.0):
    deadline = time.time() + timeout
    jobs = client.app.state.print_archive_jobs
    while time.time() < deadline:
        job = jobs.current
        if job is not None and job.action == action and job.status != "running":
            return job
        time.sleep(0.02)
    raise AssertionError(f"no {action} finished in time")


def _a_download_with_a_print_file(config):
    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid", "plate.gcode": _GCODE.encode()})


def test_a_run_reads_the_print_files_of_the_packs_it_filed(client, config):
    """No print archive named reads the libraries, so a run reads the
    print files in the packs it files, in the print archive's slot, and
    its summary says how many."""
    _a_download_with_a_print_file(config)
    _login_as_admin(client)

    run_job = _run_and_wait(client, config, _extract_csrf(client.get("/admin/import").text))

    assert 'Reading the print file in the new packs: see the <a href="/prints">Prints</a> page.' in run_job.summary
    job = _wait_for_print_archive_action(client, "print_archive_update")
    assert job.status == "succeeded"
    assert (job.payload.found, job.payload.read, job.payload.removed) == (1, 1, 0)
    [listed] = library_db.list_print_jobs(library_db.connect(config.config_path))
    assert listed["path"].endswith("/plate.gcode")


def test_a_run_into_a_library_outside_the_print_archive_reads_none(tmp_path):
    """A vendor's ready-sliced file in a library the print archive does
    not hold is not a print."""
    config = dataclasses.replace(_config(tmp_path), print_archive_paths=(tmp_path / "prints",))
    with TestClient(create_app(config)) as client:
        _a_download_with_a_print_file(config)
        _login_as_admin(client)

        run_job = _run_and_wait(client, config, _extract_csrf(client.get("/admin/import").text))

        assert run_job.status == "succeeded" and "print file" not in run_job.summary
        assert client.app.state.print_archive_jobs.current is None


def test_print_files_that_cannot_be_found_never_fail_the_run(client, config, monkeypatch):
    """The run has filed its packs by then: its report stands, and the
    next scan reads the files."""

    def broken(config, folders):
        raise RuntimeError("database is locked")

    monkeypatch.setattr("omnichest3d.webui.routes_admin_jobs.print_files_in_packs", broken)
    _a_download_with_a_print_file(config)
    _login_as_admin(client)

    run_job = _run_and_wait(client, config, _extract_csrf(client.get("/admin/import").text))

    assert run_job.status == "succeeded"
    assert "The print files in the new packs could not be found: the print archive's next scan reads them." in (
        run_job.summary
    )


def test_with_the_print_archive_busy_a_run_s_print_files_are_read_after_it(client, config):
    """A scan that listed the library before the run filed into it did not
    see the files: they are read once the slot's job has ended."""
    started, release = threading.Event(), threading.Event()

    def busy(_cancel):
        started.set()
        release.wait(5.0)
        return ""

    jobs = client.app.state.print_archive_jobs
    assert jobs.start("print_archive_scan", busy)
    assert started.wait(5.0)
    _a_download_with_a_print_file(config)
    _login_as_admin(client)
    try:
        run_job = _run_and_wait(client, config, _extract_csrf(client.get("/admin/import").text))
        assert (
            "The print archive is being read already: the print file in the new packs is read once it is done."
            in run_job.summary
        )
        assert jobs.current.action == "print_archive_scan"
        # They are read where the run filed them, so no category is renamed
        # while they wait.
        lock = client.app.state.library_lock
        assert lock.take_alone("a rename") == "the print files of new packs being read"
    finally:
        release.set()

    job = _wait_for_print_archive_action(client, "print_archive_update")
    assert job.payload.read == 1
    deadline = time.time() + 5.0
    while lock.in_use is not None and time.time() < deadline:
        time.sleep(0.02)
    assert lock.in_use is None


def test_the_prints_page_draws_a_run_s_reading_on_the_scan_s_line(client, config, monkeypatch):
    """The same line as the scan's, which says what it reads while it
    runs; the button greys and says why, and a press is refused; once it
    has ended the (i) counts the files found in the new packs."""
    from omnichest3d.execution.print_archive import PrintArchiveResult

    started, release = threading.Event(), threading.Event()

    def slow(config, files, *, unlistable=(), on_progress=None, cancel=None):
        started.set()
        release.wait(5.0)
        return PrintArchiveResult(found=len(files), read=len(files))

    monkeypatch.setattr("omnichest3d.webui.routes_admin_jobs.read_print_files", slow)
    _a_download_with_a_print_file(config)
    _login_as_admin(client)
    _run_and_wait(client, config, _extract_csrf(client.get("/admin/import").text))
    assert started.wait(5.0)
    try:
        running = client.get("/prints").text
        assert '<span class="pipeline-state">Reading the print files of the new packs…</span>' in running
        assert 'disabled title="Wait for the print files of the new packs to be read."' in running
        csrf = _extract_csrf(running)
        refused = client.post("/admin/print-archive/scan", data={"csrf_token": csrf}, follow_redirects=False)
        assert said_by(refused) == {"busy": "print-archive"}
        page = visit(client, "/prints", busy="print-archive").text
        assert "Reading the print files of new packs is already running." in page
    finally:
        release.set()
    _wait_for_print_archive_action(client, "print_archive_update")

    ended = client.get("/prints").text
    assert '<span class="pipeline-state">Done.</span>' in ended
    assert "<tr><th>In the new packs</th><td>1</td></tr>" in ended


# --- one library's models with no thumbnail, and what they actually are ---


def _hrefs(page: str, words: str) -> list[str]:
    """Each link with these words, as a browser without the swap follows
    it: the address the heading's state is in, less its place on the page."""
    found = re.findall(rf'<a(?: class="[^"]*")? href="([^"]+)"[^>]*>{re.escape(words)}</a>', page)
    return [html.unescape(href).split("#")[0] for href in found]


def _list_them(page: str) -> list[str]:
    """Each open row's List them link."""
    return _hrefs(page, "List them")


def _opened(client, page: str, heading: str) -> str:
    """The page with a heading's rows open, as its link asks for it."""
    (link,) = _hrefs(page, heading)
    return client.get(link).text


def _section(page: str, reason: str) -> str:
    """One heading's own part of the page, from its tbody on."""
    (part,) = [part for part in page.split('<tbody id="skip-')[1:] if part.startswith(f'{reason}"')]
    return part


def test_the_skipped_page_groups_by_what_the_file_is(client, config):
    """Which entries are 'not a model', and why: it is all in
    thumbnail_failures.detail. The rows sit under what they were
    recorded as, closed until the heading is opened."""
    _make_zip(
        config.stl_dl_path / "couch_clamp.zip",
        {
            "images/card_preview_a.stl": b"\x89PNG\r\n\x1a\n" + b"\x00" * 256,
            "images/card_preview_b.stl": b"\x89PNG\r\n\x1a\n" + b"\x00" * 256,
            "art.stl": b"8BPS" + b"\x00" * 256,
        },
    )
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _trigger(client, "run", csrf)
    _wait_for_job(client)
    _start_thumbnails(client)
    _wait_for_thumbnail_job(client)

    page = client.get("/admin/thumbnails/skipped?library=1").text
    opened = _opened(client, page, "Not a model")

    assert "Not a model" in page and "PNG image with a .stl extension" not in page
    assert "PNG image with a .stl extension" in opened
    assert "Photoshop document with a .stl extension" in opened
    # When a model here is tried again is stated: a failure waits for
    # its file or the drawing to change, and a model that needs too much
    # memory is tried again by every backfill.
    words = " ".join(page.split())
    assert "if its file has changed, or if a new version of the tool draws files differently" in words
    assert "needs too much memory is tried again each time thumbnails are drawn" in words
    # The code's word, which its scripts' comments may use.
    assert "backfill" not in words[words.index("<main") :]

    (pngs,) = [link for link in _list_them(opened) if "PNG" in link]
    listed = client.get(pngs).text
    assert "images/card_preview_a.stl" in listed
    assert "images/card_preview_b.stl" in listed
    assert "art.stl" not in listed  # a different row
    # Under its own row, the other row after the list.
    assert listed.index("PNG image with a .stl extension") < listed.index("images/card_preview_a.stl")
    assert listed.index("images/card_preview_b.stl") < listed.index("Photoshop document with a .stl extension")


def test_the_list_is_one_librarys_and_belongs_to_the_libraries_page(client):
    """The menu marks Libraries, the title names the library in
    quotation marks, and there is no list of every library's anymore: an
    address without one leads to the Libraries page."""
    _login_as_admin(client)

    page = client.get("/admin/thumbnails/skipped?library=1").text
    no_library = client.get("/admin/thumbnails/skipped", follow_redirects=False)

    assert '<a href="/admin/libraries" class="is-here">Libraries</a>' in page
    assert '<a href="/admin/import" class="is-here">' not in page
    assert "<h2>Models with no thumbnail in “stl_out”</h2>" in page
    assert "<title>Models with no thumbnail in “stl_out” - OmniChest 3D</title>" in page
    assert "every library" not in page
    assert no_library.status_code == 303 and no_library.headers["location"] == "/admin/libraries"


def test_the_skipped_page_is_admin_only(client):
    response = client.get("/admin/thumbnails/skipped?library=1", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"].startswith("/login")


def test_the_skipped_page_says_so_when_there_is_nothing_to_show(client):
    _login_as_admin(client)
    page = " ".join(client.get("/admin/thumbnails/skipped?library=1").text.split())
    assert "No model in “stl_out” failed its last attempt at a thumbnail. Nothing to show." in page


def test_the_skipped_page_sends_a_picture_named_like_a_model_to_its_librarys_extensions_step(client, config):
    """The button that renamed what the backfill had failed on gave way to
    each library's extensions page, which knows every such file from the
    content index. The step is in Clean up this library since its own page
    went."""
    import io as _io

    from PIL import Image as _Image

    buffer = _io.BytesIO()
    _Image.new("RGB", (8, 8), (200, 40, 40)).save(buffer, format="PNG")
    pack = config.stl_out_path / "_UNSORTED" / "wands"
    (pack / "images").mkdir(parents=True)
    (pack / "images" / "card_preview_Fleur.stl").write_bytes(buffer.getvalue())
    (pack / "wand.stl").write_bytes(b"a genuine header" + b"\x00" * 200)
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    reconcile_library(config)
    _start_thumbnails(client)
    _wait_for_thumbnail_job(client)

    page = client.get("/admin/thumbnails/skipped?library=1").text
    words = " ".join(page.split())

    assert "PNG image with a .stl extension" in _opened(client, page, "Not a model")
    assert (
        'a picture named <code>.stl</code>. <a href="/admin/libraries/1/cleanup?step=extensions">Extensions and '
        "dates</a>, in Clean up this library, gives it the extension its content calls for."
    ) in words
    assert "Fix these extensions" not in page
    assert client.post("/admin/thumbnails/relabel", data={"csrf_token": csrf}).status_code in (404, 405)


def _a_new_drawing(monkeypatch) -> None:
    """thumbnailing.DRAWING_VERSION raised, as a change to the drawing
    raises it: every recorded failure is tried once more."""
    monkeypatch.setattr(thumbnailing_mod, "DRAWING_VERSION", thumbnailing_mod.DRAWING_VERSION + 1)


def test_the_summarys_link_lists_the_files_that_backfill_counted(client, config, monkeypatch):
    """The summary said 18 models produced no thumbnail, and its link
    opened every library's 6,413 - "if someone wanted to display the "1
    could not be read" from the last pipeline import, they're out of
    luck". A failure an earlier backfill recorded, and nothing has tried
    since, stands in here for the 6,395 in Models."""
    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid", "older.stl": b"solid"})
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _trigger(client, "run", csrf)
    _wait_for_job(client)
    _wait_for_thumbnail_job(client)  # the one the run chained
    conn = library_db.connect(config.config_path)
    try:
        conn.execute(
            "UPDATE thumbnail_failures SET attempted_at = '2026-01-01T00:00:00+00:00' WHERE model_id = "
            "(SELECT id FROM models WHERE relative_path = 'older.stl')"
        )
        conn.commit()
    finally:
        conn.close()
    # A new drawing: the failure the run's own backfill recorded no
    # longer stands, and this press tries it again.
    _a_new_drawing(monkeypatch)
    _start_thumbnails(client)
    job = _wait_for_thumbnail_job(client)
    # The backfill tried both again: the older one is stamped by it too.
    assert "2 models produced no thumbnail." in job.summary
    conn = library_db.connect(config.config_path)
    try:
        conn.execute(
            "UPDATE thumbnail_failures SET attempted_at = '2026-01-01T00:00:00+00:00' WHERE model_id = "
            "(SELECT id FROM models WHERE relative_path = 'older.stl')"
        )
        conn.commit()
    finally:
        conn.close()

    # The link behind the (i) of the library's Thumbnails stage
    # (webui/stage_lines.py), where the Import page's panel had it.
    link = skipped_link(job, 1)
    page = client.get(link).text
    words = " ".join(page.split())

    assert f'started to draw the thumbnails of “stl_out” <time datetime="{job.started_at}" data-ago title="' in words
    assert "</time>. 1 model got no thumbnail." in words and "backfill" not in words[words.index("<main") :]
    (group,) = _list_them(_opened(client, page, "Unreadable"))
    assert f"since={quote(job.started_at)}" in group
    listed = client.get(group).text
    assert "model.stl" in listed
    assert "older.stl" not in listed
    # The library's own link, which counts no backfill, lists both.
    everything = " ".join(client.get("/admin/thumbnails/skipped?library=1").text.split())
    assert "2 models in “stl_out” produced no thumbnail on the last attempt" in everything


def _failures(config, stamped: dict[str, str], *, reason="not_a_model", detail="PNG image with a .stl extension"):
    """A failure recorded for each named model, at the moment given."""
    _recorded(config, {name: (reason, detail, moment) for name, moment in stamped.items()})


def _recorded(config, failures: dict[str, tuple]) -> None:
    """A failure recorded for each named model: its reason and detail,
    and the moment, when one is given."""
    conn = library_db.connect(config.config_path)
    try:
        for name, (reason, detail, *moment) in failures.items():
            (model_id,) = conn.execute("SELECT id FROM models WHERE relative_path = ?", (name,)).fetchone()
            library_db.record_thumbnail_failure(conn, model_id, reason, detail)
            if moment:
                conn.execute("UPDATE thumbnail_failures SET attempted_at = ? WHERE model_id = ?", (moment[0], model_id))
        conn.commit()
    finally:
        conn.close()


def _adopted(config, library, files: dict[str, bytes], pack: str = "Pack") -> None:
    folder = library / "_UNSORTED" / pack
    folder.mkdir(parents=True)
    for name, data in files.items():
        (folder / name).write_bytes(data)
    reconcile_library(config)


_PNG_AS_STL = b"\x89PNG\r\n\x1a\n" + b"\x00" * 256


def test_a_backfills_window_is_kept_by_its_rows_and_their_pages(client, config, monkeypatch):
    """A model tried again since the backfill is the later one's, and
    every link on the page keeps the window: the heading, List them,
    Hide, Next."""
    from omnichest3d.webui import skipped_list

    _adopted(config, config.stl_out_path, dict.fromkeys(("a.stl", "b.stl", "c.stl", "later.stl"), _PNG_AS_STL))
    _failures(
        config,
        {
            "a.stl": "2026-10-30T23:48:54.237548+00:00",
            "b.stl": "2026-10-31T00:00:00+00:00",
            "c.stl": "2026-10-31T00:01:39.947364+00:00",
            "later.stl": "2026-10-31T09:00:00+00:00",
        },
    )
    monkeypatch.setattr(skipped_list, "PAGE_SIZE", 2)
    _login_as_admin(client)
    window = urlencode(
        {"library": 1, "since": "2026-10-30T23:48:54.237548+00:00", "until": "2026-10-31T00:01:40+00:00"}
    )

    page = client.get(f"/admin/thumbnails/skipped?{window}").text
    (group,) = _list_them(_opened(client, page, "Not a model"))
    first = client.get(group).text
    (onwards,) = _hrefs(first, "Next →")
    second = client.get(onwards).text

    assert "</time>. 3 models got no thumbnail." in " ".join(page.split())
    assert "Showing 1–2 of 3" in " ".join(first.split()) and "a.stl" in first and "b.stl" in first
    assert "Showing 3–3 of 3" in " ".join(second.split()) and "c.stl" in second
    assert "later.stl" not in first + second
    # Hide closes the list and leaves the heading open.
    assert _hrefs(first, "Hide") == [f"/admin/thumbnails/skipped?{window}&open=not_a_model"]


def test_a_backfill_whose_files_were_all_tried_since_has_nothing_to_show(client, config):
    _adopted(config, config.stl_out_path, {"a.stl": _PNG_AS_STL})
    _failures(config, {"a.stl": "2026-10-31T09:00:00+00:00"})
    _login_as_admin(client)

    window = urlencode({"library": 1, "since": "2026-10-30T23:00:00+00:00", "until": "2026-10-31T00:00:00+00:00"})
    page = " ".join(client.get(f"/admin/thumbnails/skipped?{window}").text.split())

    assert "The tool started to draw the thumbnails of “stl_out” <time" in page
    assert "Every model that got no thumbnail then has been tried again or removed since. Nothing to show." in page


def test_a_librarys_link_lists_that_librarys_files(client, config, tmp_path):
    """The import's thumbnail stage counts its own library's failures,
    and its link opened every library's."""
    from omnichest3d import library_folders

    second = tmp_path / "Models"
    (second / "_UNSORTED").mkdir(parents=True)
    conn = library_db.connect(config.config_path)
    try:
        library_db.initialize_schema(conn)
        models = library_folders.add(conn, config, str(second), user_id=None)
    finally:
        conn.close()
    _adopted(config, config.stl_out_path, {"ours.stl": _PNG_AS_STL})
    _adopted(config, second, {"theirs.stl": _PNG_AS_STL})
    _failures(config, {"ours.stl": "2026-10-31T00:00:00+00:00", "theirs.stl": "2026-10-31T00:00:00+00:00"})
    _login_as_admin(client)

    page = client.get(f"/admin/thumbnails/skipped?library={models.id}").text
    words = " ".join(page.split())
    (group,) = _list_them(_opened(client, page, "Not a model"))
    listed = client.get(group).text

    assert "1 model in “Models” produced no thumbnail on the last attempt" in words
    assert "theirs.stl" in listed and "ours.stl" not in listed
    # Its own Extensions and dates step only.
    assert f'<a href="/admin/libraries/{models.id}/cleanup?step=extensions">' in page
    assert "/admin/libraries/1/" not in page


def test_the_skipped_page_refuses_a_scope_it_cannot_read(client):
    _login_as_admin(client)
    assert client.get("/admin/thumbnails/skipped?library=99").status_code == 404
    assert client.get("/admin/thumbnails/skipped?library=1&since=yesterday").status_code == 400


def _three_headings(config) -> None:
    """Six models of stl_out recorded under three headings: Unreadable
    holds three, as two rows; No embedded preview two; No geometry one."""
    names = ("a.stl", "b.stl", "c.stl", "d.stl", "e.lys", "f.lys")
    _adopted(config, config.stl_out_path, dict.fromkeys(names, _PNG_AS_STL))
    _recorded(
        config,
        {
            "a.stl": ("unreadable", "the reader returned a bare box"),
            "b.stl": ("unreadable", "the reader returned a bare box"),
            "c.stl": ("unreadable", "AssimpError: no faces"),
            "d.stl": ("no_geometry", "the reader found no triangles in it"),
            "e.lys": ("no_preview", "a .lys file"),
            "f.lys": ("no_preview", "a .lys file"),
        },
    )


def test_the_headings_come_the_largest_first_each_closed_with_its_count(client, config):
    """One heading for each thing a model was recorded as, the largest
    first, every one closed when the page opens. What a file is starts
    with a capital, as the log writes it in a sentence."""
    _three_headings(config)
    _login_as_admin(client)

    page = client.get("/admin/thumbnails/skipped?library=1").text
    geometry = _opened(client, page, "No geometry")

    headings = [page.index(f">{label}</a>") for label in ("Unreadable", "No embedded preview", "No geometry")]
    assert headings == sorted(headings)
    assert 'aria-expanded="true"' not in page
    for words in ("the reader returned a bare box", "AssimpError", "the reader found no triangles", "a .lys file"):
        assert words not in page.lower()
    assert "6 models in “stl_out” produced no thumbnail on the last attempt." in " ".join(page.split())
    assert re.search(r">Unreadable</a>\s*</th>\s*<td class=\"num\">3</td>", page)
    assert "The reader found no triangles in it" in _section(geometry, "no_geometry")
    assert 'aria-expanded="true"' in _section(geometry, "no_geometry")
    # Opening one heading leaves the others as they were.
    assert "The reader returned a bare box" not in geometry


def test_a_headings_link_carries_its_own_state_alone(client, config):
    """A click draws its own heading again and no other (webui/
    skipped_list.py), so the others keep what the admin opened: a
    heading's link never carries another heading's state."""
    _three_headings(config)
    _login_as_admin(client)

    geometry = _opened(client, client.get("/admin/thumbnails/skipped?library=1").text, "No geometry")
    (unreadable,) = _hrefs(geometry, "Unreadable")
    (closing,) = _hrefs(geometry, "No geometry")

    assert unreadable == "/admin/thumbnails/skipped?library=1&open=unreadable"
    assert closing == "/admin/thumbnails/skipped?library=1"
    # Each link names the heading it draws again.
    assert 'hx-get="/admin/thumbnails/skipped?library=1&amp;open=unreadable"' in geometry
    assert 'hx-target="#skip-unreadable" hx-select="#skip-unreadable" hx-swap="outerHTML"' in geometry


def test_a_headings_detailed_list_holds_every_model_under_it_above_its_rows(client, config, monkeypatch):
    """Detailed list opens every model under its heading, with what each
    file is, ordered by that and then by pack, a page at a time; above
    the heading's rows when both are open. Hiding it leaves the rows
    open."""
    from omnichest3d.webui import skipped_list

    _three_headings(config)
    monkeypatch.setattr(skipped_list, "PAGE_SIZE", 2)
    _login_as_admin(client)

    page = client.get("/admin/thumbnails/skipped?library=1").text
    (detailed,) = [link for link in _hrefs(page, "Detailed list") if "detailed=unreadable" in link]
    first = client.get(detailed).text
    (onwards,) = _hrefs(first, "Next →")
    second = client.get(onwards).text
    (rows,) = _hrefs(second, "Unreadable")
    both = client.get(rows).text
    (hide,) = _hrefs(both, "Hide the detailed list")
    hidden = client.get(hide).text

    shown = _section(first, "unreadable")
    assert "Every model recorded as unreadable: showing 1–2 of 3." in " ".join(shown.split())
    assert "<th>What the file is</th>" in shown
    assert shown.index("c.stl") < shown.index("AssimpError: no faces") < shown.index("a.stl")
    assert "The reader returned a bare box" in shown and "b.stl" not in shown
    assert "showing 3–3 of 3." in " ".join(_section(second, "unreadable").split()) and "b.stl" in second
    # The rows are still closed until the heading opens them, and then
    # sit under the list.
    assert 'class="skipped-row"' not in _section(second, "unreadable")
    together = _section(both, "unreadable")
    assert together.index("b.stl") < together.index('class="skipped-row"')
    assert "Every model recorded as" not in hidden and 'class="skipped-row"' in _section(hidden, "unreadable")


def _point_at_a_run(config, status: str) -> str:
    """Leave the pointer and meta a finished run leaves behind."""
    from omnichest3d.execution.run_state import (
        RunMeta,
        now_iso,
        write_current_run_pointer,
        write_run_meta,
    )

    run_id = "run-20260918T064322Z-010a0c90"
    meta = RunMeta(run_id=run_id, status=status, started_at=now_iso())
    if status != "in_progress":
        meta.completed_at = now_iso()
    write_run_meta(config.config_path, meta)
    write_current_run_pointer(config.config_path, run_id)
    return run_id


def _run_button(page: str) -> str:
    """Run…, which says in its tooltip which run is the last, and when:
    a line under the panel before."""
    return re.search(r'<a class="button" href="/admin/import/run/confirm"[^>]*>', page).group(0)


def test_a_run_is_only_current_while_it_is_running(client, config):
    run_id = _point_at_a_run(config, "in_progress")
    _login_as_admin(client)
    _prepare(client)

    page = client.get("/admin/import/run").text

    run = _run_button(page)
    assert 'title="Current run: ' in run and 'data-title-label="Current run: "' in run
    assert "Last run" not in page and run_id not in page


def test_a_finished_run_is_the_last_one_not_the_current_one(client, config):
    # The pointer is never cleared, so this is what the page showed two
    # days after the run: "Current run: ... (completed)".
    _point_at_a_run(config, "completed")
    _login_as_admin(client)
    _prepare(client)

    page = client.get("/admin/import/run").text

    assert 'data-title-label="Last run: "' in _run_button(page)
    assert "Current run" not in page


def test_the_last_run_is_its_start_said_as_a_moment_not_its_name(client, config):
    """The time as a reader wants it. The server writes it in UTC, and
    says so; base.html writes it in the reader's own time and date
    format."""
    from omnichest3d.execution.run_state import read_run_meta

    run_id = _point_at_a_run(config, "undone")
    started = read_run_meta(config.config_path, run_id).started_at
    _login_as_admin(client)
    _prepare(client)

    page = client.get("/admin/import/run").text

    run = _run_button(page)
    assert f'title="Last run: {started[:10]} {started[11:16]} UTC"' in run
    assert f'data-title-time="{started}"' in run
    # Neither its name nor its status is said anywhere on the page.
    assert run_id not in page and "(undone)" not in page


def test_no_pointer_at_all_says_no_run_yet(client):
    _login_as_admin(client)
    _prepare(client)

    page = client.get("/admin/import/run").text

    assert 'title="No run yet."' in _run_button(page)
    assert "Current run" not in page
    assert "Last run" not in page


# --- the picture beside a planned archive (the pre-check's Cover column) ---


def _pixels(response) -> tuple[int, int]:
    """What was actually served, in pixels."""
    import io

    from PIL import Image

    return Image.open(io.BytesIO(response.content)).size


def _precheck_with_a_picture(client, config):
    """A pre-check in the job slot, over one archive whose picture
    arrived beside it and one whose did not. Returns both unit ids."""
    from PIL import Image

    _make_zip(config.stl_dl_path / "向日葵笔壳_stls.zip", {"model.stl": b"solid"})
    Image.new("RGB", (900, 600), (200, 60, 60)).save(config.stl_dl_path / "向日葵笔壳_stls.jpg")
    _make_zip(config.stl_dl_path / "no_picture.zip", {"model.stl": b"solid too"})

    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _trigger(client, "precheck", csrf)
    job = _wait_for_job(client)
    assert job.status == "succeeded"
    ids = {up.unit.display_name: up.unit.unit_id for up in job.payload.unit_plans}
    return ids["向日葵笔壳_stls"], ids["no_picture"]


def test_the_planned_units_cover_is_served_from_the_download_folder(client, config):
    with_picture, _without = _precheck_with_a_picture(client, config)

    resp = client.get(f"/admin/import/units/{with_picture}/cover")

    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/jpeg"
    # Downsampled, never the original: the file on disk is a 900x600 JPEG.
    assert len(resp.content) < (config.stl_dl_path / "向日葵笔壳_stls.jpg").stat().st_size
    # And the source is untouched - the pre-check reads stl_dl, it does
    # not write to it.
    assert (config.stl_dl_path / "向日葵笔壳_stls.jpg").exists()


def test_the_hover_size_is_not_answered_out_of_the_rows_cache(client, config):
    """The same URL path serves both sizes, so the size has to be part of
    the validator - otherwise the browser hands the hover panel the
    256 px copy it already holds for the row."""
    with_picture, _without = _precheck_with_a_picture(client, config)

    thumb = client.get(f"/admin/import/units/{with_picture}/cover?size=thumb")
    full = client.get(f"/admin/import/units/{with_picture}/cover?size=full")

    assert thumb.headers["etag"] != full.headers["etag"]
    # Measured as pixels, not bytes: a picture that resamples badly can
    # come back LARGER at the smaller size, which says nothing about
    # what was served.
    from PIL import Image

    from omnichest3d.webui import routes_admin_precheck

    # The source fitted to the preview size and never upscaled - 900x600 at
    # the shipped 1024, smaller in the suite, which renders previews at 320
    # (tests/conftest.py). Still bigger than the row's copy either way,
    # which is what this test is about.
    fitted = Image.new("RGB", (900, 600))
    fitted.thumbnail((routes_admin_precheck.PREVIEW_SIZE_PX,) * 2)
    assert _pixels(thumb) == (256, 171)
    assert _pixels(full) == fitted.size
    assert max(fitted.size) > 256


def test_a_browser_that_already_has_the_cover_is_told_so(client, config):
    with_picture, _without = _precheck_with_a_picture(client, config)
    first = client.get(f"/admin/import/units/{with_picture}/cover")

    again = client.get(
        f"/admin/import/units/{with_picture}/cover",
        headers={"If-None-Match": first.headers["etag"]},
    )

    assert again.status_code == 304
    assert again.content == b""


def test_a_unit_with_no_picture_has_no_cover_to_serve(client, config):
    _with_picture, without = _precheck_with_a_picture(client, config)

    assert client.get(f"/admin/import/units/{without}/cover").status_code == 404



def test_a_loose_models_own_picture_is_served(client, config):
    """TOM.3mf beside TOM.jpg, one download whose picture is one of its own
    files - read where it is, downsampled, never written."""
    from PIL import Image

    (config.stl_dl_path / "Dragon.stl").write_bytes(
        b"solid t\nfacet normal 0 0 1\n outer loop\n  vertex 0 0 0\n  vertex 1 0 0\n  vertex 0 1 0\n"
        b" endloop\nendfacet\nendsolid t\n"
    )
    Image.new("RGB", (900, 600), (60, 120, 200)).save(config.stl_dl_path / "Dragon.jpg")
    _login_as_admin(client)
    _trigger(client, "precheck", _extract_csrf(client.get("/admin/import").text))
    job = _wait_for_job(client)
    unit_id = next(up.unit.unit_id for up in job.payload.unit_plans if up.unit.display_name == "Dragon")

    resp = client.get(f"/admin/import/units/{unit_id}/cover?size=thumb")

    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/jpeg"
    assert _pixels(resp) == (256, 171)
    assert (config.stl_dl_path / "Dragon.jpg").stat().st_size > len(resp.content)

def test_a_cover_url_from_a_pre_check_that_is_gone_is_a_404(client, config):
    """The report IS the index: no pre-check in the slot, no picture -
    the same way the name boxes on a stale page stop saving."""
    with_picture, _without = _precheck_with_a_picture(client, config)
    client.app.state.pipeline_jobs.current = None

    assert client.get(f"/admin/import/units/{with_picture}/cover").status_code == 404


def test_a_made_up_unit_id_is_a_404(client, config):
    _precheck_with_a_picture(client, config)

    assert client.get("/admin/import/units/deadbeef/cover").status_code == 404


def _precheck_with_a_video(client, config, make_video):
    """A pre-check over one archive whose only picture is a turntable."""
    _make_zip(config.stl_dl_path / "Turntable Only.zip", {"model.stl": b"solid"})
    # 320 px, so the row's 256 and the hover panel's 1024 are genuinely
    # two different pictures - `thumbnail` never enlarges, and the
    # default 64 px fixture would come back identical at both sizes.
    make_video(config.stl_dl_path / "Turntable Only.mp4", size=320)

    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _trigger(client, "precheck", csrf)
    job = _wait_for_job(client)
    assert job.status == "succeeded"
    return next(
        up.unit.unit_id for up in job.payload.unit_plans if up.unit.display_name == "Turntable Only"
    )


def test_a_clip_wearing_an_image_name_is_covered_by_a_frame_of_it(
    client, config, make_video
):
    """One vendor serves an animated preview as an MP4 named `.gif`.
    Routed by its extension it would reach Pillow, which cannot open it,
    and this route would answer 404."""
    from omnichest3d.webui import precheck_posters

    precheck_posters.clear()
    _make_zip(config.stl_dl_path / "Turbine.zip", {"model.stl": b"solid"})
    real_mp4 = make_video(config.stl_dl_path / "Turbine.mp4", size=320)
    real_mp4.rename(config.stl_dl_path / "Turbine.gif")

    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _trigger(client, "precheck", csrf)
    job = _wait_for_job(client)
    unit_id = next(
        up.unit.unit_id for up in job.payload.unit_plans if up.unit.display_name == "Turbine"
    )

    resp = client.get(f"/admin/import/units/{unit_id}/cover")

    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/jpeg"
    assert len(resp.content) > 100


def test_a_real_gif_animates_in_the_panel_and_not_in_the_row(client, config):
    """A GIF is the one still format that moves, and the hover panel is
    an <img>, so the original bytes animate in it for free. The row's
    256 px copy stays a rendered JPEG: a page of animated originals is
    the bandwidth this route exists to refuse."""
    from PIL import Image

    _make_zip(config.stl_dl_path / "Banner.zip", {"model.stl": b"solid"})
    frames = [Image.new("RGB", (320, 240), c) for c in ((200, 30, 30), (30, 30, 200))]
    frames[0].save(
        config.stl_dl_path / "Banner.gif", save_all=True, append_images=frames[1:], duration=100, loop=0
    )

    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _trigger(client, "precheck", csrf)
    job = _wait_for_job(client)
    unit_id = next(
        up.unit.unit_id for up in job.payload.unit_plans if up.unit.display_name == "Banner"
    )

    row = client.get(f"/admin/import/units/{unit_id}/cover?size=thumb")
    panel = client.get(f"/admin/import/units/{unit_id}/cover?size=full")

    assert row.headers["content-type"] == "image/jpeg"
    assert panel.headers["content-type"] == "image/gif"
    assert panel.content == (config.stl_dl_path / "Banner.gif").read_bytes()


def test_a_video_only_unit_is_covered_by_a_frame_of_it(client, config, make_video):
    from omnichest3d.webui import precheck_posters

    precheck_posters.clear()
    unit_id = _precheck_with_a_video(client, config, make_video)

    resp = client.get(f"/admin/import/units/{unit_id}/cover")

    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/jpeg"
    # A real frame out of the clip, not a placeholder: the fixture's
    # second half is a bright square on black.
    assert len(resp.content) > 100
    assert (config.stl_dl_path / "Turntable Only.mp4").exists()


def test_the_clip_is_decoded_once_for_both_sizes(client, config, make_video, monkeypatch):
    """The point of the cache. The row asks for 256 px and the hover
    panel asks for 1024 px seconds later; decoding the same eight
    seconds of video twice to answer them is what this avoids."""
    from omnichest3d.rendering import video_poster
    from omnichest3d.webui import precheck_posters

    precheck_posters.clear()
    unit_id = _precheck_with_a_video(client, config, make_video)

    decodes = []
    real = video_poster.render_poster

    def counted(path):
        decodes.append(path)
        return real(path)

    monkeypatch.setattr(precheck_posters, "render_poster", counted)

    thumb = client.get(f"/admin/import/units/{unit_id}/cover?size=thumb")
    full = client.get(f"/admin/import/units/{unit_id}/cover?size=full")
    again = client.get(f"/admin/import/units/{unit_id}/cover?size=thumb")

    assert len(decodes) == 1
    assert thumb.status_code == full.status_code == again.status_code == 200
    assert again.content == thumb.content
    # Two sizes out of the one decode. The clip is 320 px, and
    # `thumbnail` never enlarges, so the hover's is the frame itself.
    assert _pixels(thumb) == (256, 256)
    assert _pixels(full) == (320, 320)
    assert thumb.headers["etag"] != full.headers["etag"]


def test_a_clip_that_will_not_decode_says_so_and_is_not_tried_again(client, config, make_video):
    """A broken file in stl_dl would otherwise be decoded again on every
    page load, for as long as it sits there being broken. A 422 with a
    sentence: the file is there, and a new pre-check will not make it
    decode."""
    from omnichest3d.rendering import video_poster
    from omnichest3d.webui import precheck_posters

    precheck_posters.clear()
    unit_id = _precheck_with_a_video(client, config, make_video)
    clip = config.stl_dl_path / "Turntable Only.mp4"
    clip.write_bytes(clip.read_bytes()[:120])

    decodes = []
    real = video_poster.render_poster

    def counted(path):
        decodes.append(path)
        return real(path)

    precheck_posters.render_poster = counted
    try:
        first = client.get(f"/admin/import/units/{unit_id}/cover")
        second = client.get(f"/admin/import/units/{unit_id}/cover")
    finally:
        precheck_posters.render_poster = real

    assert first.status_code == second.status_code == 422
    assert "Pressing Prepare again will not change that." in first.json()["detail"]
    assert len(decodes) == 1


def test_a_re_downloaded_clip_is_decoded_again(client, config, make_video):
    """The file's own mtime and size are in the cache key for the same
    reason they are in the ETag: the same name is not the same clip."""
    from omnichest3d.rendering import video_poster
    from omnichest3d.webui import precheck_posters

    precheck_posters.clear()
    unit_id = _precheck_with_a_video(client, config, make_video)
    first = client.get(f"/admin/import/units/{unit_id}/cover")

    decodes = []
    real = video_poster.render_poster

    def counted(path):
        decodes.append(path)
        return real(path)

    precheck_posters.render_poster = counted
    try:
        # Black throughout, so the frame it yields cannot be mistaken for
        # the bright one the first clip gave.
        make_video(config.stl_dl_path / "Turntable Only.mp4", frames=40, size=320, black_for=40)
        second = client.get(f"/admin/import/units/{unit_id}/cover")
    finally:
        precheck_posters.render_poster = real

    assert first.status_code == second.status_code == 200
    assert len(decodes) == 1
    assert second.content != first.content


def test_the_poster_cache_does_not_grow_without_limit():
    from omnichest3d.webui import precheck_posters

    precheck_posters.clear()
    for n in range(precheck_posters.MAX_ENTRIES + 20):
        precheck_posters._remember((f"/clip-{n}.mp4", 1, 1, 256), b"x")

    assert len(precheck_posters._cache) == precheck_posters.MAX_ENTRIES
    # The oldest went, not the newest.
    assert ("/clip-0.mp4", 1, 1, 256) not in precheck_posters._cache
    assert (f"/clip-{precheck_posters.MAX_ENTRIES + 19}.mp4", 1, 1, 256) in precheck_posters._cache


# --- the Tags column (planning/pack_tags.py) -------------------------
#
# The third editable cell, and the simplest: a tag is a fact about one
# unit, so nothing else on the page changes meaning when one is added.


def _add_tag(client, unit_id, name, csrf, *, htmx=True):
    return client.post(
        f"/admin/import/units/{unit_id}/tags",
        data={"csrf_token": csrf, "name": name},
        headers={"HX-Request": "true"} if htmx else {},
        follow_redirects=False,
    )


def _remove_tag(client, unit_id, name, csrf, *, htmx=True):
    return client.post(
        f"/admin/import/units/{unit_id}/tags/remove",
        data={"csrf_token": csrf, "name": name},
        headers={"HX-Request": "true"} if htmx else {},
        follow_redirects=False,
    )


def _one_planned(client, config, name="Dragon"):
    _make_zip(config.stl_dl_path / f"{name}.zip", {"model.stl": b"solid"})
    csrf, planned = _precheck(client, config)
    return csrf, planned[0].unit.unit_id


def test_a_tag_typed_in_the_precheck_is_stored_and_comes_back_as_a_chip(client, config):
    from omnichest3d.planning import pack_tags

    csrf, unit_id = _one_planned(client, config)

    resp = _add_tag(client, unit_id, "Gambrel", csrf)

    assert resp.status_code == 200
    assert 'class="tag-chip"' in resp.text
    assert ">Gambrel<" in resp.text
    assert pack_tags.load(config.config_path) == {unit_id: ["Gambrel"]}


def test_several_tags_at_once_with_a_comma_between(client, config):
    """"Alvaran, Genie, Statue" is three tags, not one."""
    from omnichest3d.planning import pack_tags

    csrf, unit_id = _one_planned(client, config, name="Alvaran and Genie")

    resp = _add_tag(client, unit_id, "Alvaran, Genie, Statue", csrf)

    assert resp.text.count('class="tag-chip"') == 3
    assert pack_tags.load(config.config_path) == {unit_id: ["Alvaran", "Genie", "Statue"]}


def test_the_tag_box_comes_back_with_its_id_so_the_cursor_stays_in_it(client, config):
    """htmx gives focus back to the element with the same id as the one
    that had it before the swap: Enter adds the tag, and the next can be
    typed straight away."""
    csrf, unit_id = _one_planned(client, config)

    resp = _add_tag(client, unit_id, "Gambrel", csrf)

    assert f'id="tag-input-{unit_id}"' in resp.text
    assert f'id="tag-input-{unit_id}"' in client.get("/admin/import").text


def test_the_response_is_the_one_cell_and_nothing_wider(client, config):
    """The standing rule for an edit that saves itself: anything wider
    re-renders the boxes beside it and throws away what was typed into
    them but not yet left."""
    csrf, unit_id = _one_planned(client, config)

    resp = _add_tag(client, unit_id, "Gambrel", csrf)

    assert resp.text.startswith('<div class="tags-cell"')
    assert "<table" not in resp.text
    assert "name-cell-input" not in resp.text


def test_a_tag_is_normalised_before_it_is_stored(client, config):
    from omnichest3d.planning import pack_tags

    csrf, unit_id = _one_planned(client, config)

    _add_tag(client, unit_id, "  Star   Wars ", csrf)

    assert pack_tags.load(config.config_path) == {unit_id: ["Star Wars"]}


def test_a_refused_tag_says_so_under_the_box_and_keeps_the_others(client, config):
    from omnichest3d.planning import pack_tags

    csrf, unit_id = _one_planned(client, config)
    _add_tag(client, unit_id, "Gambrel", csrf)

    resp = _add_tag(client, unit_id, "x" * 200, csrf)

    assert resp.status_code == 200
    assert "name-cell-error" in resp.text
    assert "at most 64 characters" in resp.text
    assert pack_tags.load(config.config_path) == {unit_id: ["Gambrel"]}


def test_an_empty_box_is_a_no_op_rather_than_a_refusal(client, config):
    """Submitting nothing is how a person changes their mind about
    typing."""
    from omnichest3d.planning import pack_tags

    csrf, unit_id = _one_planned(client, config)

    resp = _add_tag(client, unit_id, "   ", csrf)

    assert resp.status_code == 200
    assert "name-cell-error" not in resp.text
    assert pack_tags.load(config.config_path) == {}


def test_a_chip_can_be_taken_off_again(client, config):
    from omnichest3d.planning import pack_tags

    csrf, unit_id = _one_planned(client, config)
    _add_tag(client, unit_id, "Gambrel", csrf)
    _add_tag(client, unit_id, "Dragon", csrf)

    resp = _remove_tag(client, unit_id, "Gambrel", csrf)

    assert resp.status_code == 200
    assert ">Gambrel<" not in resp.text
    assert ">Dragon<" in resp.text
    assert pack_tags.load(config.config_path) == {unit_id: ["Dragon"]}


def test_removing_a_tag_that_is_not_there_is_not_an_error(client, config):
    """The operator pressed the same cross twice, or two windows are
    looking at one unit."""
    csrf, unit_id = _one_planned(client, config)

    resp = _remove_tag(client, unit_id, "never added", csrf)

    assert resp.status_code == 200
    assert "name-cell-error" not in resp.text


def test_the_tags_survive_a_full_page_load(client, config):
    """The report in the job slot is revised too, so a reload shows what
    the run will act on rather than what the report held when it ran."""
    csrf, unit_id = _one_planned(client, config)
    _add_tag(client, unit_id, "Gambrel", csrf)

    page = client.get("/admin/import").text

    assert ">Gambrel<" in page


def test_a_plain_form_post_redirects_instead_of_swapping(client, config):
    """The no-JavaScript path, the same POST-redirect-GET the other two
    cells use."""
    from omnichest3d.planning import pack_tags

    csrf, unit_id = _one_planned(client, config)

    resp = _add_tag(client, unit_id, "Gambrel", csrf, htmx=False)

    assert resp.status_code == 303
    assert resp.headers["location"] == "/admin/import"
    assert pack_tags.load(config.config_path) == {unit_id: ["Gambrel"]}


def test_a_tag_edit_needs_an_admin_and_the_csrf_token(client, config):
    csrf, unit_id = _one_planned(client, config)

    bad_token = _add_tag(client, unit_id, "Gambrel", "not-the-token")
    assert bad_token.status_code == 403

    client.post("/logout", data={"csrf_token": csrf}, follow_redirects=False)
    signed_out = _add_tag(client, unit_id, "Gambrel", csrf)
    assert signed_out.status_code in (303, 401, 403)


def test_a_unit_that_will_not_become_a_pack_cannot_be_tagged(client, config):
    """The column is offered only on rows that will become packs. An
    orphan never does, so it has no cell - and this is the guard behind
    that."""
    from omnichest3d.planning import pack_tags

    _make_zip(config.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    (config.stl_dl_path / "stray.log").write_bytes(b"a log file")
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _trigger(client, "precheck", csrf)
    job = _wait_for_job(client)
    orphan = next(
        up for up in job.payload.unit_plans if up.unit.kind.value == "orphan"
    )

    resp = _add_tag(client, orphan.unit.unit_id, "Gambrel", csrf)

    assert resp.status_code == 200
    assert "Press Prepare again" in resp.text
    assert pack_tags.load(config.config_path) == {}


def test_an_edit_against_a_precheck_that_is_gone_says_so(client, config):
    csrf, _unit_id = _one_planned(client, config)

    resp = _add_tag(client, "a-unit-id-from-nowhere", "Gambrel", csrf)

    assert resp.status_code == 200
    assert "Press Prepare again to edit tags" in resp.text


# --- the Category column (planning/pack_categories.py) ---------------


def _set_category(client, unit_id, category, csrf, *, htmx=True):
    return client.post(
        f"/admin/import/units/{unit_id}/category",
        data={"csrf_token": csrf, "category": category},
        headers={"HX-Request": "true"} if htmx else {},
        follow_redirects=False,
    )


def test_a_category_chosen_in_the_precheck_is_stored_and_shown(client, config):
    from omnichest3d.planning import pack_categories

    csrf, unit_id = _one_planned(client, config)

    resp = _set_category(client, unit_id, "Fantasy", csrf)

    assert resp.status_code == 200
    assert 'value="Fantasy"' in resp.text
    assert "is-chosen" in resp.text
    assert pack_categories.load(config.config_path) == {unit_id: "Fantasy"}


def test_the_report_itself_moves_the_unit_to_the_new_folder(client, config):
    """What the run will read if Run is pressed without touching the page
    again - and what a reload redraws from."""
    csrf, unit_id = _one_planned(client, config)
    _set_category(client, unit_id, "Fantasy", csrf)

    job = _wait_for_job(client)
    plan = next(up for up in job.payload.unit_plans if up.unit.unit_id == unit_id)
    assert plan.destination.stl_out_path == config.stl_out_path / "Fantasy" / "Dragon"
    assert 'value="Fantasy"' in client.get("/admin/import").text


def test_a_category_typed_in_another_case_takes_the_existing_spelling(client, config):
    """`fantasy` beside an existing `Fantasy` would be a second folder on a
    case-sensitive share and a second category in the database."""
    from omnichest3d import library_db
    from omnichest3d.execution import content_index
    from omnichest3d.execution.pack_scan import scan_pack
    from omnichest3d.execution.run_state import UnitRecord
    from omnichest3d.planning import pack_categories

    existing = config.stl_out_path / "Fantasy" / "Wyvern"
    existing.mkdir(parents=True)
    # Not the download's `solid`: a pack holding the same bytes is what
    # the download would be recognised as.
    (existing / "w.stl").write_bytes(b"solid wyvern")
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    pack_id = library_db.record_accepted_unit(
        conn,
        "run-0",
        UnitRecord(
            unit_id="u-wyvern", display_name="Wyvern", kind="single_archive",
            sources=["/dl/w.zip"], destination_path=str(existing), outcome="extracted",
            marketing_strings_db_version=1,
        ),
        scan_pack(existing),
    )
    # Indexed, as the run that accepted it would have: a library holding a
    # pack nothing has indexed keeps the pre-check closed.
    content_index.index_pack(conn, pack_id, existing)
    conn.close()
    csrf, unit_id = _one_planned(client, config)

    _set_category(client, unit_id, "fantasy", csrf)

    assert pack_categories.load(config.config_path) == {unit_id: "Fantasy"}


def test_choosing_unsorted_or_emptying_the_box_takes_the_choice_back(client, config):
    from omnichest3d.planning import pack_categories

    csrf, unit_id = _one_planned(client, config)
    _set_category(client, unit_id, "Fantasy", csrf)

    resp = _set_category(client, unit_id, "", csrf)

    assert pack_categories.load(config.config_path) == {}
    assert 'value="" placeholder="_UNSORTED"' in resp.text


def test_a_category_that_cannot_be_a_folder_is_refused_under_the_box(client, config):
    from omnichest3d.planning import pack_categories

    csrf, unit_id = _one_planned(client, config)

    resp = _set_category(client, unit_id, "../outside", csrf)

    assert resp.status_code == 200
    assert "name-cell-error" in resp.text
    assert "slash" in resp.text
    # The typed text stays in the box to be corrected.
    assert 'value="../outside"' in resp.text
    assert pack_categories.load(config.config_path) == {}


def test_a_taken_folder_in_the_new_category_is_warned_about_on_the_same_row(client, config):
    """The warning lives under the Pack name box, where every destination
    warning on this page does, so the response carries that cell too."""
    csrf, unit_id = _one_planned(client, config)
    (config.stl_out_path / "Fantasy" / "Dragon").mkdir(parents=True)

    resp = _set_category(client, unit_id, "Fantasy", csrf)

    assert f'id="name-cell-{unit_id}" hx-swap-oob="true"' in resp.text
    assert "is already a pack in Fantasy" in resp.text


def test_a_folder_of_the_name_at_the_top_of_stl_tmp_is_not_warned_about(client, config):
    """A run extracts into a folder of its own, so a folder of the pack's
    name at the top of stl_tmp, another program's perhaps, is in nobody's
    way."""
    csrf, unit_id = _one_planned(client, config)
    (config.stl_tmp_path / "Dragon").mkdir()

    resp = _set_category(client, unit_id, "Fantasy", csrf)

    assert f'id="name-cell-{unit_id}" hx-swap-oob="true"' in resp.text
    assert "so the run will skip this item" not in resp.text
    assert (config.stl_tmp_path / "Dragon").is_dir()


def test_renaming_a_unit_keeps_the_category_it_was_given(client, config):
    """The Pack name box re-resolves the destination, and it must not
    drop the pack back into _UNSORTED while doing it."""
    csrf, unit_id = _one_planned(client, config)
    _set_category(client, unit_id, "Fantasy", csrf)

    _set_name(client, unit_id, "Red Dragon", csrf)

    job = _wait_for_job(client)
    plan = next(up for up in job.payload.unit_plans if up.unit.unit_id == unit_id)
    assert plan.destination.stl_out_path == config.stl_out_path / "Fantasy" / "Red Dragon"


def test_joining_a_pack_set_swaps_the_category_box_for_a_note(client, config):
    """A member of a set that merges is filed with it, by the set's own
    row, and extracted into _UNSORTED until the merge moves it - so the
    Pack set box changes where this archive is headed without anybody
    touching the Category box, and says so in it. It is the SECOND
    archive joining that makes the set merge, so it is the first one's
    cell that has to change."""
    _make_zip(config.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    _make_zip(config.stl_dl_path / "Dragon Renders.zip", {"model.stl": b"solid too"})
    csrf, planned = _precheck(client, config)
    ids = {up.unit.display_name: up.unit.unit_id for up in planned}
    _set_category(client, ids["Dragon"], "Fantasy", csrf)

    def join(name):
        return client.post(
            f"/admin/import/units/{ids[name]}/pack-set",
            data={"csrf_token": csrf, "pack_set": "Dragons"},
            headers={"HX-Request": "true"},
        )

    def category_of(name):
        job = _wait_for_job(client)
        return next(up for up in job.payload.unit_plans if up.unit.unit_id == ids[name]).destination.category

    alone = join("Dragon")
    # One archive merges nothing: it is still its own pack, in its own
    # category, and its box stays a box.
    assert "with its pack set" not in alone.text
    assert category_of("Dragon") == "Fantasy"

    second = join("Dragon Renders")

    # Dragon leaves Attention required, so the whole report comes back.
    assert f'id="category-cell-{ids["Dragon"]}"' in second.text
    assert "with its pack set" in second.text
    assert category_of("Dragon") == "_UNSORTED"


def _one_archive_and_its_cover_in_a_set(client, config):
    """One archive and a picture no pass could place, put in one pack
    set - planned, the picture as the set's cover. Returns (csrf,
    archive id, cover id)."""
    from PIL import Image

    _make_zip(config.stl_dl_path / "League October.zip", {"model.stl": b"solid"})
    Image.new("RGB", (60, 40), (200, 60, 60)).save(config.stl_dl_path / "the painted one.jpg")
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _trigger(client, "precheck", csrf)
    ids = {up.unit.display_name: up.unit.unit_id for up in _wait_for_job(client).payload.unit_plans}
    for name, unit_id in ids.items():
        pack_sets.set_for(config.config_path, unit_id=unit_id, name="League October", source_name=name)
    _trigger(client, "precheck", csrf)
    report = _wait_for_job(client).payload
    assert report.pack_sets[0].ready
    assert all(up.outcome is UnitOutcome.PLANNED for up in report.unit_plans)
    return csrf, ids["League October"], ids["the painted one.jpg"]


def test_a_category_chosen_for_a_set_of_one_archive_is_kept(client, config):
    """The box is offered, so the route must not refuse every set member
    - or a chosen category resets to _UNSORTED the moment it is picked."""
    from omnichest3d.planning import pack_categories

    csrf, archive, _cover = _one_archive_and_its_cover_in_a_set(client, config)

    resp = _set_category(client, archive, "Fantasy", csrf)

    assert 'value="Fantasy"' in resp.text
    assert "is-chosen" in resp.text
    assert pack_categories.load(config.config_path) == {archive: "Fantasy"}
    plan = next(up for up in _wait_for_job(client).payload.unit_plans if up.unit.unit_id == archive)
    assert plan.destination.category == "Fantasy"


def test_a_member_of_a_set_that_merges_still_cannot_choose_one(client, config):
    """The one refusal that stays: its pack is the set's, filed on the
    set's own row."""
    from omnichest3d.planning import pack_categories

    _make_zip(config.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    _make_zip(config.stl_dl_path / "Dragon Renders.zip", {"model.stl": b"solid too"})
    csrf, planned = _precheck(client, config)
    for up in planned:
        pack_sets.set_for(config.config_path, unit_id=up.unit.unit_id, name="Dragons", source_name="d")
    csrf, planned = _precheck(client, config)

    resp = _set_category(client, planned[0].unit.unit_id, "Fantasy", csrf)

    assert "with its pack set" in resp.text
    assert pack_categories.load(config.config_path) == {}


def test_a_set_s_cover_offers_no_category_and_no_tags(client, config):
    """It becomes no pack: a category or a tag given to it was stored
    against the picture and applied to nothing. The second row of the
    same screenshot offered a Category box for it."""
    from omnichest3d.planning import pack_categories, pack_tags

    csrf, _archive, cover = _one_archive_and_its_cover_in_a_set(client, config)
    page = client.get("/admin/import").text

    category_cell = page.split(f'id="category-cell-{cover}"', 1)[1].split("</div>", 1)[0]
    assert "with its pack" in category_cell and "<input" not in category_cell
    tags_cell = page.split(f'id="tags-cell-{cover}"', 1)[1].split("</div>", 1)[0]
    assert "<form" not in tags_cell

    assert "Press Prepare again" in _set_category(client, cover, "Fantasy", csrf).text
    _add_tag(client, cover, "painted", csrf)
    assert pack_categories.load(config.config_path) == {}
    assert pack_tags.load(config.config_path) == {}


def test_leaving_a_set_of_two_gives_the_other_archive_its_category_back(client, config):
    _make_zip(config.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    _make_zip(config.stl_dl_path / "Dragon Renders.zip", {"model.stl": b"solid too"})
    csrf, planned = _precheck(client, config)
    ids = {up.unit.display_name: up.unit.unit_id for up in planned}
    _set_category(client, ids["Dragon"], "Fantasy", csrf)
    for name in ids:
        client.post(
            f"/admin/import/units/{ids[name]}/pack-set",
            data={"csrf_token": csrf, "pack_set": "Dragons"},
            headers={"HX-Request": "true"},
        )

    resp = client.post(
        f"/admin/import/units/{ids['Dragon Renders']}/pack-set",
        data={"csrf_token": csrf, "reset": "1"},
        headers={"HX-Request": "true"},
    )

    # Alone in its set, Dragon is held, with its own category again for
    # when the set lets it go.
    assert resp.headers["HX-Retarget"] == "#precheck-report"
    job = _wait_for_job(client)
    dragon = next(up for up in job.payload.unit_plans if up.unit.unit_id == ids["Dragon"])
    assert dragon.outcome is UnitOutcome.NEEDS_ATTENTION
    assert dragon.destination.category == "Fantasy"


def test_a_unit_that_will_not_become_a_pack_cannot_be_given_a_category(client, config):
    from omnichest3d.planning import pack_categories

    _make_zip(config.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    (config.stl_dl_path / "stray.log").write_bytes(b"a log file")
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _trigger(client, "precheck", csrf)
    job = _wait_for_job(client)
    orphan = next(up for up in job.payload.unit_plans if up.unit.kind.value == "orphan")

    resp = _set_category(client, orphan.unit.unit_id, "Fantasy", csrf)

    assert "Press Prepare again to choose categories" in resp.text
    assert pack_categories.load(config.config_path) == {}


def test_a_category_edit_needs_the_csrf_token(client, config):
    _csrf, unit_id = _one_planned(client, config)
    assert _set_category(client, unit_id, "Fantasy", "not-the-token").status_code == 403


# --- a pack set's own Category and Tags ---------------


def _thunderheads(client, config, *, cover=False):
    """Two archives in the pack set "Thunderheads", and optionally a
    picture as its cover. Returns (csrf, ids by display name)."""
    from PIL import Image

    _make_zip(config.stl_dl_path / "Duskpool.zip", {"model.stl": b"solid"})
    _make_zip(config.stl_dl_path / "Elektra.zip", {"model.stl": b"solid too"})
    if cover:
        Image.new("RGB", (60, 40), (200, 60, 60)).save(config.stl_dl_path / "team.jpg")
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _trigger(client, "precheck", csrf)
    ids = {up.unit.display_name: up.unit.unit_id for up in _wait_for_job(client).payload.unit_plans}
    for name, unit_id in ids.items():
        pack_sets.set_for(config.config_path, unit_id=unit_id, name="Thunderheads", source_name=name)
    _trigger(client, "precheck", csrf)
    assert _wait_for_job(client).payload.pack_sets[0].merges
    return csrf, ids


def _post_set(client, what, csrf, *, htmx=True, **fields):
    return client.post(
        f"/admin/import/pack-sets/{what}",
        data={"csrf_token": csrf, "set_name": "Thunderheads", **fields},
        headers={"HX-Request": "true"} if htmx else {},
        follow_redirects=False,
    )


def test_a_set_s_category_is_stored_and_moves_the_pack_it_makes(client, config):
    csrf, _ids = _thunderheads(client, config)

    resp = _post_set(client, "category", csrf, category="Marvel")

    assert resp.status_code == 200
    assert 'value="Marvel"' in resp.text and "is-chosen" in resp.text
    assert pack_sets.categories(config.config_path) == {"Thunderheads": "Marvel"}
    (plan,) = _wait_for_job(client).payload.pack_sets
    assert plan.destination == config.stl_out_path / "Marvel" / "Thunderheads"
    # The State cell comes along out of band - its warning is about the
    # folder this just changed - and nothing else on the row does.
    assert 'id="pack-set-state-' in resp.text and 'hx-swap-oob="true"' in resp.text
    assert "tag-add" not in resp.text


def test_a_set_s_category_takes_an_existing_category_s_spelling(client, config, monkeypatch):
    from omnichest3d import library_db

    csrf, _ids = _thunderheads(client, config)
    monkeypatch.setattr(library_db, "list_categories", lambda conn: ["Marvel"])

    _post_set(client, "category", csrf, category="marvel")

    assert pack_sets.categories(config.config_path) == {"Thunderheads": "Marvel"}


def test_a_refused_set_category_stays_in_the_box_with_the_reason(client, config):
    csrf, _ids = _thunderheads(client, config)

    resp = _post_set(client, "category", csrf, category="../outside")

    assert 'value="../outside"' in resp.text
    assert "name-cell-error" in resp.text
    assert pack_sets.categories(config.config_path) == {}


def test_a_taken_folder_in_the_set_s_category_is_warned_about(client, config):
    csrf, _ids = _thunderheads(client, config)
    (config.stl_out_path / "Marvel" / "Thunderheads").mkdir(parents=True)

    resp = _post_set(client, "category", csrf, category="Marvel")

    assert "Marvel already has a pack called “Thunderheads”." in resp.text


def test_a_set_s_tag_is_given_to_every_archive_and_not_the_cover(client, config):
    """Written through, so the run's own per-archive tagging and the
    merge's union put it on the pack - and on each separate pack if the
    set cannot be built."""
    from omnichest3d.planning import pack_tags

    csrf, ids = _thunderheads(client, config, cover=True)

    resp = _post_set(client, "tags", csrf, name="Marvel, Anti-heroes")

    assert pack_tags.load(config.config_path) == {
        ids["Duskpool"]: ["Marvel", "Anti-heroes"],
        ids["Elektra"]: ["Marvel", "Anti-heroes"],
    }
    assert resp.text.count('<span class="tag-chip">') == 2
    assert 'id="pack-set-tag-chips-' in resp.text
    (plan,) = _wait_for_job(client).payload.pack_sets
    assert plan.tags == ["Marvel", "Anti-heroes"]


def test_a_tag_an_archive_already_had_shows_on_the_set_and_comes_off_it(client, config):
    """Nothing typed before the set existed disappears from view, and
    removing it from the set removes it from every archive - one still
    carrying it would put it back on the pack."""
    from omnichest3d.planning import pack_tags

    csrf, ids = _thunderheads(client, config)
    pack_tags.add(config.config_path, unit_id=ids["Duskpool"], name="Merc", source_name="Duskpool")
    _post_set(client, "tags", csrf, name="merc")
    _trigger(client, "precheck", csrf)
    _wait_for_job(client)
    page = client.get("/admin/import").text
    assert page.count('<span class="tag-chip">Merc') == 1

    _post_set(client, "tags/remove", csrf, name="MERC")

    assert pack_tags.load(config.config_path) == {}


def test_a_refused_set_tag_is_refused_once_and_the_others_are_kept(client, config):
    from omnichest3d.planning import pack_tags

    csrf, ids = _thunderheads(client, config)

    resp = _post_set(client, "tags", csrf, name="Marvel, " + "x" * 300)

    assert resp.text.count("name-cell-error") == 1
    assert pack_tags.load(config.config_path)[ids["Duskpool"]] == ["Marvel"]


def test_an_archive_with_no_room_for_another_tag_is_named(client, config):
    from omnichest3d.planning import pack_tags

    csrf, ids = _thunderheads(client, config)
    for n in range(pack_tags.MAX_TAGS_PER_UNIT):
        pack_tags.add(config.config_path, unit_id=ids["Elektra"], name=f"t{n}", source_name="Elektra")

    resp = _post_set(client, "tags", csrf, name="Marvel")

    assert "Elektra: an item can carry" in resp.text
    assert "Marvel" in pack_tags.load(config.config_path)[ids["Duskpool"]]


def test_an_archive_in_a_set_that_merges_offers_no_tags_of_its_own(client, config):
    """A page drawn before the archive joined may still post; the answer
    is the note, inside the chips element the tag queue swaps."""
    from omnichest3d.planning import pack_tags

    csrf, ids = _thunderheads(client, config)

    resp = _add_tag(client, ids["Duskpool"], "Merc", csrf)

    assert f'id="tag-chips-{ids["Duskpool"]}"' in resp.text
    assert "with its pack set" in resp.text
    assert pack_tags.load(config.config_path) == {}


def test_joining_a_set_swaps_the_tags_box_for_a_note_and_leaving_gives_it_back(client, config):
    _make_zip(config.stl_dl_path / "Duskpool.zip", {"model.stl": b"solid"})
    _make_zip(config.stl_dl_path / "Elektra.zip", {"model.stl": b"solid too"})
    csrf, planned = _precheck(client, config)
    ids = {up.unit.display_name: up.unit.unit_id for up in planned}

    def pack_set(name, value):
        data = {"csrf_token": csrf, "pack_set": value} if value else {"csrf_token": csrf, "reset": "1"}
        return client.post(
            f"/admin/import/units/{ids[name]}/pack-set", data=data, headers={"HX-Request": "true"}
        )

    pack_set("Duskpool", "Thunderheads")
    joined = pack_set("Elektra", "Thunderheads")
    assert f'id="tags-cell-{ids["Duskpool"]}"' in joined.text
    assert 'action="/admin/import/pack-sets/tags"' in joined.text

    # Left alone, Duskpool is held; out of the set, it is planned again,
    # with its own Tags box.
    pack_set("Elektra", "")
    left = pack_set("Duskpool", "")
    assert f'id="tags-cell-{ids["Duskpool"]}"' in left.text
    duskpool_cell = left.text.split(f'id="tags-cell-{ids["Duskpool"]}"', 1)[1]
    assert f'action="/admin/import/units/{ids["Duskpool"]}/tags"' in duskpool_cell


def test_renaming_a_set_keeps_its_category_on_the_page(client, config):
    csrf, _ids = _thunderheads(client, config)
    _post_set(client, "category", csrf, category="Marvel")

    resp = client.post(
        "/admin/import/pack-sets/rename",
        data={"csrf_token": csrf, "old_name": "Thunderheads", "new_name": "Thunderheads Heroes"},
        headers={"HX-Request": "true"},
    )

    assert 'value="Marvel"' in resp.text
    (plan,) = _wait_for_job(client).payload.pack_sets
    assert plan.destination == config.stl_out_path / "Marvel" / "Thunderheads Heroes"


def test_a_set_of_one_archive_and_its_cover_takes_no_set_category(client, config):
    csrf, _archive, _cover = _one_archive_and_its_cover_in_a_set(client, config)

    resp = client.post(
        "/admin/import/pack-sets/category",
        data={"csrf_token": csrf, "set_name": "League October", "category": "Fantasy"},
        headers={"HX-Request": "true"},
    )

    assert "Press Prepare again" in resp.text
    assert pack_sets.categories(config.config_path) == {}


def test_the_set_s_boxes_need_an_admin_and_the_csrf_token(client, config):
    csrf, _ids = _thunderheads(client, config)

    assert _post_set(client, "category", "wrong", category="Marvel").status_code == 403
    assert _post_set(client, "tags", "wrong", name="Marvel").status_code == 403
    client.post("/logout", data={"csrf_token": csrf})
    assert _post_set(client, "category", csrf, category="Marvel").status_code in (303, 401, 403)
    assert pack_sets.categories(config.config_path) == {}


# --- a page whose pre-check the server no longer holds --


def test_the_page_can_ask_whether_its_pre_check_is_still_held(client, config):
    """An unattended update restarted the server under an open pre-check,
    and nothing on the page said so. The page carries its pre-check's id
    and asks; the answer is about the job slot, which is all a restart
    loses."""
    from omnichest3d.report.render import precheck_id

    _make_zip(config.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    csrf, _planned = _precheck(client, config)
    first = precheck_id(_wait_for_job(client).payload)
    page = client.get("/admin/import").text

    assert f'data-precheck="{first}"' in page
    assert '<p class="precheck-gone" role="alert" hidden>' in page
    held = client.get("/admin/import/precheck/held", params={"id": first})
    assert held.json() == {"held": True}
    assert held.headers["cache-control"] == "no-store"
    assert client.get("/admin/import/precheck/held", params={"id": "something else"}).json() == {"held": False}

    _trigger(client, "precheck", csrf)
    _wait_for_job(client)

    assert client.get("/admin/import/precheck/held", params={"id": first}).json() == {"held": False}


def test_asking_whether_a_pre_check_is_held_needs_an_admin(client, config):
    r = client.get("/admin/import/precheck/held", params={"id": "x"}, follow_redirects=False)
    assert r.status_code in (303, 401, 403)


# --- what a pre-check picture that will not load says ------


def _one_download_beside(client, config, picture_name, picture_bytes=None, make_video=None):
    _make_zip(config.stl_dl_path / "ToothBrink+Dispenser.zip", {"model.stl": b"solid"})
    if make_video is not None:
        make_video(config.stl_dl_path / "clip.mp4", size=320).rename(config.stl_dl_path / picture_name)
    else:
        (config.stl_dl_path / picture_name).write_bytes(picture_bytes)
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _trigger(client, "precheck", csrf)
    (up,) = [up for up in _wait_for_job(client).payload.unit_plans if up.unit.kind.value != "orphan"]
    return up


def test_a_jpg_that_is_really_a_clip_is_covered_by_a_frame_of_it(client, config, make_video):
    """A `.jpg` that is an MP4 is shown as one - a frame - instead of a
    picture nothing could draw."""
    from omnichest3d.webui import precheck_posters

    precheck_posters.clear()
    up = _one_download_beside(client, config, "ToothBrink+Dispenser.jpg", make_video=make_video)

    resp = client.get(f"/admin/import/units/{up.unit.unit_id}/cover", params={"size": "full"})

    assert up.unit.cover_videos and not up.unit.cover_images
    assert resp.status_code == 200 and resp.headers["content-type"] == "image/jpeg"


def test_a_picture_that_cannot_be_drawn_says_why_and_not_to_pre_check_again(client, config):
    """The panel must not say to run the pre-check again about a file a
    new pre-check can do nothing for."""
    up = _one_download_beside(client, config, "ToothBrink+Dispenser.jpg", b"\xff\xd8\xff\xe0 then nothing useful")

    resp = client.get(f"/admin/import/units/{up.unit.unit_id}/cover", params={"size": "full"})

    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail.startswith("This picture cannot be shown: ")
    assert detail.endswith("Pressing Prepare again will not change that.")


def test_a_picture_gone_from_stl_dl_says_to_pre_check_again(client, config):
    from PIL import Image

    _make_zip(config.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    Image.new("RGB", (40, 30), (200, 60, 60)).save(config.stl_dl_path / "Dragon.jpg")
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)
    _trigger(client, "precheck", csrf)
    (up,) = _wait_for_job(client).payload.unit_plans
    (config.stl_dl_path / "Dragon.jpg").unlink()

    resp = client.get(f"/admin/import/units/{up.unit.unit_id}/cover", params={"size": "full"})

    assert resp.status_code == 404
    assert "no longer in the download folder" in resp.json()["detail"]
    assert "Press Prepare" in resp.json()["detail"]


def test_a_unit_the_server_does_not_know_says_the_pre_check_is_gone(client, config):
    _login_as_admin(client)

    resp = client.get("/admin/import/units/0123456789abcdef/cover", params={"size": "full"})

    assert resp.status_code == 404
    assert resp.json()["detail"] == "The server no longer has what Prepare found. Press Prepare to continue."


def test_a_run_leaves_paused_thumbnails_paused_and_says_so(client, config):
    """An admin paused the backfill, and a finished run is not a reason to undo
    that - every library's thumbnails paused."""
    from omnichest3d import library_folders

    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    library_folders.sync(conn, config)
    library_folders.hold_every_library(conn, user_id=None)
    conn.close()
    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})
    _login_as_admin(client)
    csrf = _extract_csrf(client.get("/admin/import").text)

    run_job = _run_and_wait(client, config, csrf)

    assert run_job.status == "succeeded"
    assert "wait for their thumbnails: its thumbnails are paused" in run_job.summary
    assert client.app.state.thumbnail_backfill_jobs.current is None


# --- the time left by the size left of each type ---


def _paced_panel():
    """The live adapter with a DrawingPace, both on one clock the test
    moves, as the backfill hands it over (paced_by)."""
    from omnichest3d.execution.draw_estimate import Rates
    from omnichest3d.execution.drawing_pace import DrawingPace
    from omnichest3d.webui import routes_admin_jobs
    from omnichest3d.webui.pipeline_jobs import JobState, PipelineJobRunner

    clock = {"now": 1000.0}
    tick = lambda: clock["now"]  # noqa: E731
    jobs = PipelineJobRunner()
    jobs.current = JobState(action="thumbnails", status="running", started_at="2026-12-02T00:00:00+00:00")
    progress = routes_admin_jobs._LiveThumbnailProgress(jobs, now=lambda: datetime(2026, 12, 2, 12, 0, tzinfo=UTC))
    progress._rate._clock = tick
    progress._clock = tick
    drawing = DrawingPace(Rates(by_kind={}, overall=None), tick)
    progress.paced_by(drawing)
    return jobs, progress, drawing, clock


def _paced_model(model_id, size, name=None):
    return {"id": model_id, "ext": "stl", "size_bytes": size, "relative_path": name or f"m{model_id}.stl"}


def _draw_one(progress, drawing, clock, index, total, model, seconds):
    drawing.started(model)
    progress.unit_started(index, total, model["relative_path"], model["size_bytes"])
    clock["now"] += seconds
    drawing.finished(model, drawn=True)
    progress.unit_finished(index, total, model["relative_path"], model["size_bytes"], seconds, True, "")


def test_the_time_left_is_the_size_left_of_each_type_not_a_count():
    """Three 1 MB STLs at a second each, then one of 100 MB and one of 1
    MB left: 101 seconds, where a count would say two."""
    jobs, progress, drawing, clock = _paced_panel()
    done = [_paced_model(i, 1_000_000) for i in range(3)]
    left = [_paced_model(10, 100_000_000), _paced_model(11, 1_000_000)]
    drawing.found(done + left)
    progress.scan_finished(5, 1)
    for index, model in enumerate(done):
        _draw_one(progress, drawing, clock, index, 5, model, 1.0)

    snapshot = jobs.current.progress
    assert snapshot.rate_note == "1.0s per model · 2 to go · 1 minute left"
    assert snapshot.finishes_at == "2026-12-02T12:01:41+00:00"
    assert snapshot.own_time_left


def test_a_model_far_past_its_size_is_named_and_then_no_time_is_left(monkeypatch):
    """"Processing Greater_Eagle_full_wing_B.chitubox (143 MB), 12
    minutes...". Once it is the only model left there is no time left
    and no finish time, on the panel and in the progress control."""
    from omnichest3d.webui import activity

    jobs, progress, drawing, clock = _paced_panel()
    done = [_paced_model(i, 1_000_000) for i in range(3)]
    slow = {
        "id": 10,
        "ext": "chitubox",
        "size_bytes": 143_000_000,
        "relative_path": "Greater_Eagle_full_wing_B.chitubox",
    }
    drawing.found([*done, slow])
    progress.scan_finished(4, 2)
    for index, model in enumerate(done):
        _draw_one(progress, drawing, clock, index, 4, model, 1.0)
    drawing.started(slow)
    progress.unit_started(3, 4, slow["relative_path"], slow["size_bytes"])
    clock["now"] += 12 * 60

    progress.tick()

    snapshot = jobs.current.progress
    assert snapshot.current == "Processing Greater_Eagle_full_wing_B.chitubox (143.00 MB), 12 minutes..."
    assert snapshot.time_left is None and snapshot.finishes_at is None
    assert snapshot.rate_note == "1.0s per model · 1 to go"
    # The progress control takes the job's word, and never counts models
    # at a pace of its own instead.
    monkeypatch.setattr(type(jobs.current), "seconds_left", lambda self, now=None: 99.0)
    task = activity._task("thumbnails", jobs.current, None, {})
    assert task.seconds_left is None


def test_the_time_left_falls_while_a_model_is_drawn():
    """Worked out again every few seconds while nothing finishes (a tick),
    with the time spent on the model taken off: a finish time already
    past is not left on the page."""
    jobs, progress, drawing, clock = _paced_panel()
    done = [_paced_model(i, 1_000_000) for i in range(3)]
    big = _paced_model(10, 400_000_000)
    drawing.found([*done, big])
    progress.scan_finished(4, 1)
    for index, model in enumerate(done):
        _draw_one(progress, drawing, clock, index, 4, model, 1.0)
    drawing.started(big)
    progress.unit_started(3, 4, big["relative_path"], big["size_bytes"])
    before = jobs.current.progress
    clock["now"] += 90

    progress.tick()
    after = jobs.current.progress

    assert before.time_left.startswith("6 minutes left")
    assert after.time_left.startswith("5 minutes left")
    assert after.finishes_at < before.finishes_at
    assert after.rate_note.startswith("1.0s per model · 1 to go · 5 minutes")


def test_a_tick_sooner_than_the_page_asks_publishes_nothing():
    from omnichest3d.webui.routes_admin_jobs import TICK_SECONDS

    jobs, progress, drawing, clock = _paced_panel()
    first = _paced_model(0, 1_000_000)
    drawing.found([first, *(_paced_model(i, 1_000_000) for i in range(1, 5))])
    progress.scan_finished(5, 1)
    drawing.started(first)
    progress.unit_started(0, 5, first["relative_path"], first["size_bytes"])
    published = jobs.current.progress
    clock["now"] += TICK_SECONDS / 2

    progress.tick()

    assert jobs.current.progress is published
    clock["now"] += TICK_SECONDS

    progress.tick()

    assert jobs.current.progress is not published


def test_the_backfill_hands_the_panel_the_size_it_will_draw_and_not_what_it_refuses(tmp_path):
    """A model over the render limit adds nothing to the time left: it is
    refused, or given its picture, without being drawn."""
    from tests.unit.test_thumbnailing import _config, _make_dest, _record_pack, _sized, _write_cube_stl
    from omnichest3d.execution.thumbnailing import generate_missing_thumbnails

    cfg = dataclasses.replace(_config(tmp_path), max_model_bytes=2 * 1024**3)
    conn = library_db.connect(cfg.config_path)
    library_db.initialize_schema(conn)
    dest = _make_dest(tmp_path, "pack")
    for name in ("a.stl", "huge.stl", "c.stl"):
        _write_cube_stl(dest / name)
    _record_pack(conn, dest, "pack")
    _sized(conn, "huge.stl", 5 * 1024**3)
    seen = {}

    class Panel:
        def scan_started(self): ...
        def scan_finished(self, total_units, workers): ...
        def paced_by(self, drawing):
            seen["drawing"] = drawing
        def unit_started(self, index, total, name, size_bytes):
            seen.setdefault("left", seen["drawing"].models_left)
        def unit_finished(self, *args): ...

    generate_missing_thumbnails(cfg, Panel())

    assert seen["left"] == 2
    assert seen["drawing"].models_left == 0
