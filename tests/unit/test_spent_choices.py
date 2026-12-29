"""What is forgotten once a download is gone (planning/spent_choices.py):
one list of choice files for the run, Delete now and the pre-check alike,
so a file added to one is not missed by another, and a download deleted
by hand is forgotten by the next pre-check that no longer finds it."""

import importlib
import logging
import os
import pkgutil
import zipfile
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from omnichest3d import planning
from omnichest3d.config import Config
from omnichest3d.discovery.models import unit_id_of_name
from omnichest3d.planning import (
    cover_choices,
    delete_choices,
    freespace,
    name_overrides,
    overlap_choices,
    pack_categories,
    pack_libraries,
    pack_sets,
    pack_tags,
    pack_technologies,
    spent_choices,
    volumes_apart,
)
from omnichest3d.planning.dryrun import run_dry_run

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


@pytest.fixture(autouse=True)
def plenty_of_space(monkeypatch):
    monkeypatch.setattr(freespace.shutil, "disk_usage", lambda _p: _DiskUsage(1024**4, 0, 1024**4))


def _config(tmp_path) -> Config:
    for name in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / name).mkdir()
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


def _zip(path, model: bytes) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("model.stl", model)


def _type_everything(config_path, unit_id: str, source_name: str, picture_id: str) -> None:
    """One entry for `unit_id` in each of the ten choice files."""
    name_overrides.set_name(config_path, unit_id=unit_id, name="Red Dragon", source_name=source_name)
    pack_sets.set_for(config_path, unit_id=unit_id, name="Dragons Set", source_name=source_name)
    pack_tags.add(config_path, unit_id=unit_id, name="nsfw", source_name=source_name)
    pack_categories.set_for(config_path, unit_id=unit_id, category="Dragons", source_name=source_name)
    pack_libraries.set_for(config_path, unit_id=unit_id, library=2, source_name=source_name)
    pack_technologies.set_for(config_path, unit_id=unit_id, technology="fdm", found=None, source_name=source_name)
    overlap_choices.set_choice(
        config_path, unit_id=unit_id, choice=overlap_choices.IMPORT, pack_id=7, pack_name="Dragon",
        source_name=source_name,
    )
    cover_choices.set_for(
        config_path, unit_id=picture_id, target_unit_id=unit_id, source_name="render.jpg", target_name=source_name
    )
    delete_choices.approve(config_path, unit_id=unit_id, pack_id=7, pack_name="Dragon", source_name=source_name)
    # Nobody typed this one: a run wrote it down.
    volumes_apart.remember(
        config_path, SimpleNamespace(unit_id=unit_id, display_name=source_name, sources=[]), "they do not fit"
    )


def _held(config_path) -> dict[str, set[str]]:
    return {
        choices.__name__.rsplit(".", 1)[1]: choices.unit_ids(config_path)
        for choices, _what in spent_choices.CHOICE_FILES
    }


def test_every_choice_file_is_forgotten():
    """A planning module with a `forget` keeps choices by unit_id, and is
    in the list - Delete now once missed the library choice this way."""
    with_forget = {
        name
        for _finder, name, _pkg in pkgutil.iter_modules(planning.__path__)
        if callable(getattr(importlib.import_module(f"omnichest3d.planning.{name}"), "forget", None))
    }
    listed = {choices.__name__.rsplit(".", 1)[1] for choices, _what in spent_choices.CHOICE_FILES}

    assert with_forget - {"spent_choices"} == listed
    assert len(listed) == 10
    # and each can say what it holds, for the pre-check to forget what
    # is gone (forget_gone)
    assert all(callable(getattr(choices, "unit_ids", None)) for choices, _what in spent_choices.CHOICE_FILES)


def test_a_download_of_one_file_is_forgotten_by_its_own_id():
    assert spent_choices.spent_ids("abc", ["/stl_dl/Dragon.zip"]) == ["abc"]


def test_a_joined_set_is_forgotten_by_each_volume_s_id_too():
    sources = ["/stl_dl/Alpha.rar", "/stl_dl/Beta.rar"]

    assert spent_choices.spent_ids("joined", sources) == [
        "joined", unit_id_of_name("Alpha.rar"), unit_id_of_name("Beta.rar")
    ]


def test_what_was_typed_for_a_download_deleted_by_hand_is_forgotten_by_the_next_pre_check(tmp_path, caplog):
    """Model.zip, a dragon, named, filed, tagged and given a technology,
    then deleted from the share by hand. The next Model.zip, a teapot,
    used to come up as Red Dragon in Dragons."""
    cfg = _config(tmp_path)
    dragon = cfg.stl_dl_path / "Model.zip"
    _zip(dragon, b"solid dragon")
    (cfg.stl_dl_path / "Knight.stl").write_bytes(b"solid knight")
    dragon_id = unit_id_of_name("Model.zip")
    knight_id = unit_id_of_name("Knight.stl")
    _type_everything(cfg.config_path, dragon_id, "Model.zip", unit_id_of_name("render.jpg"))
    name_overrides.set_name(cfg.config_path, unit_id=knight_id, name="Sir Knight", source_name="Knight.stl")

    dragon.unlink()
    with caplog.at_level(logging.INFO, logger="omnichest3d.planning.dryrun"):
        run_dry_run(cfg)

    held = _held(cfg.config_path)
    assert held.pop("name_overrides") == {knight_id}
    assert held == dict.fromkeys(held, set())
    # A download still there keeps what was typed for it.
    assert name_overrides.load(cfg.config_path) == {knight_id: "Sir Knight"}
    assert "forgot 1 pre-check tag choice(s) whose downloads are no longer in the download folder" in caplog.text

    _zip(dragon, b"solid teapot, another model altogether")
    teapot = next(up for up in run_dry_run(cfg).unit_plans if up.unit.display_name == "Model")
    assert teapot.destination.stl_tmp_folder_name == "Model"
    assert not teapot.destination.hand_set
    assert teapot.tags == []
    assert teapot.technology is None


def test_an_entry_under_one_of_a_download_s_files_is_kept(tmp_path):
    """Kept while the download is there: one typed on a file's own row
    before another file of its stem joined it, and a picture placed with
    it by "Cover of…", whose id is the orphan's it was."""
    cfg = _config(tmp_path)
    _zip(cfg.stl_dl_path / "Model.zip", b"solid dragon")
    Image.new("RGB", (16, 16), (200, 30, 30)).save(cfg.stl_dl_path / "render.jpg", "JPEG")
    (cfg.stl_dl_path / "Knight.stl").write_bytes(b"solid knight")
    (cfg.stl_dl_path / "Knight.txt").write_text("print it at 0.1 mm")
    knight_id = unit_id_of_name("Knight.stl")
    pack_tags.add(cfg.config_path, unit_id=knight_id, name="knights", source_name="Knight.stl")
    cover_choices.set_for(
        cfg.config_path,
        unit_id=unit_id_of_name("render.jpg"),
        target_unit_id=unit_id_of_name("Model.zip"),
        source_name="render.jpg",
        target_name="Model.zip",
    )

    report = run_dry_run(cfg)

    units = {up.unit.display_name: up.unit for up in report.unit_plans}
    assert [s.name for s in units["Knight"].sources] == ["Knight.stl", "Knight.txt"]
    assert [c.file.name for c in units["Model"].cover_images] == ["render.jpg"]
    assert pack_tags.unit_ids(cfg.config_path) == {knight_id}
    assert cover_choices.load(cfg.config_path) == {unit_id_of_name("render.jpg"): unit_id_of_name("Model.zip")}


def test_a_download_folder_holding_nothing_on_the_system_disk_forgets_nothing(tmp_path, monkeypatch, caplog):
    """An empty folder on the system disk is what a share that is not
    mounted leaves: it must never read as every download deleted."""
    cfg = _config(tmp_path)
    gone = unit_id_of_name("Model.zip")
    pack_tags.add(cfg.config_path, unit_id=gone, name="nsfw", source_name="Model.zip")
    monkeypatch.setattr(spent_choices, "_on_the_system_disk", lambda folder: True)

    with caplog.at_level(logging.WARNING, logger="omnichest3d.planning.spent_choices"):
        assert spent_choices.forget_gone(cfg.config_path, cfg.stl_dl_path, []) == []

    assert pack_tags.unit_ids(cfg.config_path) == {gone}
    assert "kept what was typed for 1 download(s) no longer in" in caplog.text

    # On a share of its own, an empty folder is one whose downloads went.
    monkeypatch.setattr(spent_choices, "_on_the_system_disk", lambda folder: False)
    assert spent_choices.forget_gone(cfg.config_path, cfg.stl_dl_path, []) == [("pre-check tag choice(s)", 1)]
    assert pack_tags.unit_ids(cfg.config_path) == set()


def test_the_system_disk_is_told_by_its_device(tmp_path):
    assert spent_choices._on_the_system_disk(Path("/etc")) is (os.stat("/etc").st_dev == os.stat("/").st_dev)
    assert spent_choices._on_the_system_disk(Path("/")) is True
    # One that cannot be asked counts as on it: nothing is forgotten.
    assert spent_choices._on_the_system_disk(tmp_path / "not there") is True
