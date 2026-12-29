"""The version stands in one place, omnichest3d/version.py, and everybody can
read it: beside the title of every page, and in the log."""

from __future__ import annotations

import logging
import tomllib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from omnichest3d import cli, version
from omnichest3d.config import Config
from omnichest3d.webui import forms
from omnichest3d.webui.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(("number", "shown"), [("0.2.0.dev0", "0.2.0-experimental"), ("0.2.0", "0.2.0")])
def test_a_version_before_its_release_is_shown_as_its_images_tag(monkeypatch, number, shown):
    monkeypatch.setattr(version, "VERSION", number)

    assert version.shown() == shown


def test_the_package_takes_its_number_from_the_module():
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())

    assert pyproject["project"]["dynamic"] == ["version"]
    assert pyproject["tool"]["setuptools"]["dynamic"]["version"] == {"attr": "omnichest3d.version.VERSION"}


@pytest.fixture
def config(tmp_path):
    for name in ("downloads", "unpacking", "library", "config"):
        (tmp_path / name).mkdir()
    return Config(
        stl_dl_path=tmp_path / "downloads",
        stl_tmp_path=tmp_path / "unpacking",
        stl_out_path=tmp_path / "library",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=0.0,
        free_space_safety_margin=1.15,
    )


def test_a_page_shows_the_version_beside_the_title(config):
    """Before the login too: somebody who cannot sign in reports that."""
    with TestClient(create_app(config)) as client:
        page = client.get("/setup").text

    assert f'OmniChest 3D</a> <span class="site-version">{version.shown()}</span></h1>' in page


def test_the_log_says_the_version_as_the_server_starts(config, monkeypatch, caplog):
    monkeypatch.setattr(cli.Config, "from_env", classmethod(lambda cls: config))
    monkeypatch.setattr(cli, "configure_logging", lambda *args, **kwargs: None)
    monkeypatch.setattr(forms.Server, "run", lambda self: setattr(self, "started", True))

    with caplog.at_level(logging.INFO, logger="omnichest3d.cli"):
        assert cli.main(["serve"]) == 0

    assert f"OmniChest 3D {version.shown()} starts" in caplog.messages
