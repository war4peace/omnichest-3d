"""A running server serves the templates it started with
(webui/templating.py): an edit on disk waits for the restart that also
brings the Python behind it.
"""

import logging
import os
import re
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from omnichest3d.config import Config
from omnichest3d.webui import app as app_module
from omnichest3d.webui.app import create_app
from omnichest3d.webui.templating import (
    TEMPLATES_DIR,
    build_templates,
    load_every_template,
    templates,
)


def _write(path, text):
    """Write a template and move its mtime on, so a reloading Jinja could
    not miss the change however coarse the file system's clock is."""
    before = path.stat().st_mtime if path.exists() else 0
    path.write_text(text)
    os.utime(path, (before + 10, before + 10))


def _client(directory):
    """A scratch server over `directory`, started the way create_app
    starts the real one."""
    templates = build_templates(directory)
    load_every_template(templates)
    app = FastAPI()

    @app.get("/{name}")
    def page(request: Request, name: str):
        return templates.TemplateResponse(request, name)

    return TestClient(app)


def test_a_template_edited_on_disk_is_not_reread_by_a_running_server(tmp_path):
    _write(tmp_path / "page.html", "as it started")
    client = _client(tmp_path)
    assert client.get("/page.html").text == "as it started"

    # What a commit does on the reference server: the template changes
    # under the running process, and its Python waits for a restart.
    _write(tmp_path / "page.html", "{{ wizard.step }}")

    response = client.get("/page.html")
    assert response.status_code == 200
    assert response.text == "as it started"


def test_a_page_nobody_has_opened_yet_is_also_the_one_it_started_with(tmp_path):
    # Both live 500s were a page's first visit after the edit: Jinja reads
    # a template the first time it is asked for, so the startup has to.
    _write(tmp_path / "page.html", "as it started")
    client = _client(tmp_path)
    _write(tmp_path / "page.html", "{{ view.lines[0] }}")

    assert client.get("/page.html").text == "as it started"


def test_every_template_is_kept_however_many_there_are(tmp_path):
    # Jinja's default cache holds 400 and reads again from disk whatever
    # it drops, which would bring the old hazard back one template at a
    # time once there are more of them.
    for n in range(450):
        _write(tmp_path / f"page{n}.html", f"page {n} as it started")
    client = _client(tmp_path)
    for n in range(450):
        _write(tmp_path / f"page{n}.html", "edited")

    assert client.get("/page0.html").text == "page 0 as it started"
    assert client.get("/page449.html").text == "page 449 as it started"


def test_a_template_that_does_not_compile_is_logged_and_the_rest_still_load(tmp_path, caplog):
    _write(tmp_path / "broken.html", "{% if %}")
    _write(tmp_path / "page.html", "as it started")

    with caplog.at_level(logging.ERROR, logger="omnichest3d.webui.templating"):
        client = _client(tmp_path)
    _write(tmp_path / "page.html", "edited")

    assert [r.getMessage() for r in caplog.records] == [
        "the template broken.html does not compile; its page will fail until it is fixed"
    ]
    assert client.get("/page.html").text == "as it started"


def test_every_page_s_template_compiles(caplog):
    # What the startup loads. A template that fails here would be logged
    # at every start and its page would fail.
    fresh = build_templates(TEMPLATES_DIR)
    with caplog.at_level(logging.ERROR, logger="omnichest3d.webui.templating"):
        load_every_template(fresh)

    assert caplog.records == []
    assert {name for _, name in fresh.env.cache} == set(fresh.env.list_templates())
    assert len(fresh.env.list_templates()) > 100


#: Classes written in two pieces, a prefix and what the page fills in,
#: such as `log-{{ entry.level | lower }}`: a class of the stylesheet
#: that starts with one is written so, and the piece itself must be in a
#: template. The value, when set, is the class the piece is always beside
#: (`import-check is-{{ check.state }}`), since `is-` alone would let any
#: `.is-...` rule pass.
PIECES = {
    "activity-": None,
    "badge-printed-": None,
    "by-": None,
    "chart-part-": None,
    "import-stage-": None,
    "import-step-": None,
    "import-tab-": None,
    "is-": "import-check",
    "log-": None,
    "printer-dot-": None,
    "watch-": "watch",
    "wizard-step-": None,
}


def test_every_class_the_stylesheet_names_is_written_somewhere():
    """Twelve rules of style.css styled classes no template, Python file or
    script wrote, the Libraries page's, the Junk and Extensions steps', the
    Pack names list's and two more, left behind as the pages changed. A class
    is looked for whole, not as part of a longer name: the id junk-looking
    does not write the class junk-look."""
    package = Path(TEMPLATES_DIR).parents[1]
    static = package / "webui" / "static"
    written = "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in [*package.rglob("*.py"), *Path(TEMPLATES_DIR).rglob("*.html"), *static.glob("*.js")]
    )
    css = re.sub(r"/\*.*?\*/", "", (static / "style.css").read_text(encoding="utf-8"), flags=re.S)
    selectors = [part for block in re.findall(r"([^{}]+)\{", css) for part in block.split(",")]

    words = set(re.findall(r"[\w-]+", written))

    unwritten = []
    for selector in selectors:
        for name in re.findall(r"\.([a-zA-Z][\w-]*)", selector):
            if name in words:
                continue
            prefix = next((p for p in PIECES if name.startswith(p)), None)
            if prefix is None or (PIECES[prefix] and f".{PIECES[prefix]}" not in selector):
                unwritten.append(f"{name} in {selector.strip()}")
    assert not unwritten, f"style.css styles classes nothing writes: {sorted(set(unwritten))}"
    for prefix, beside in PIECES.items():
        piece = re.escape(f"{beside} {prefix}" if beside else prefix) + r"\{\{"
        assert re.search(piece, written), f"no template writes the piece {prefix}{{{{ ... }}}}"


def test_the_server_loads_its_templates_when_it_starts(tmp_path, monkeypatch):
    loaded = []
    monkeypatch.setattr(app_module, "load_every_template", loaded.append)

    create_app(
        Config(
            stl_dl_path=tmp_path / "stl_dl",
            stl_tmp_path=tmp_path / "stl_tmp",
            stl_out_path=tmp_path / "stl_out",
            config_path=tmp_path / "config",
            log_level="INFO",
            free_space_floor_gb=50.0,
            free_space_safety_margin=1.15,
        )
    )

    assert loaded == [templates]
    assert templates.env.auto_reload is False


def test_a_page_s_values_are_still_escaped(tmp_path):
    # The environment is built here now, not by Starlette, so this is the
    # one of Starlette's settings that has to be carried over by hand.
    _write(tmp_path / "page.html", "{{ name }}")
    page = build_templates(tmp_path).get_template("page.html")

    assert page.render(name="<script>") == "&lt;script&gt;"


@pytest.mark.parametrize("setting", ["trim_blocks", "lstrip_blocks"])
def test_the_whitespace_settings_are_still_on(setting):
    assert getattr(templates.env, setting) is True
