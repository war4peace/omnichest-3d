"""Two RAR sets saved under one name: no volume of either is deleted, and
the Import page says that they do not belong together, whether Prepare can
tell them apart or only the run's extraction does."""

from __future__ import annotations

import os
import random
import subprocess
from collections import namedtuple
from pathlib import Path

import pytest

from omnichest3d.config import Config
from omnichest3d.discovery import volume_sets
from omnichest3d.discovery.models import IntakeKind, IntakeUnit, SourceFile
from omnichest3d.execution.dispatch import extract_unit
from omnichest3d.execution.runner import run_batch
from omnichest3d.planning import freespace, pack_sets, volumes_apart
from omnichest3d.planning.dryrun import run_dry_run
from omnichest3d.report.models import NeedsAttentionReason, RealUnitOutcome, UnitOutcome
from omnichest3d.report.render import render_dry_run_html, render_run_report_html

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


@pytest.fixture(autouse=True)
def plenty_of_space(monkeypatch):
    monkeypatch.setattr(freespace.shutil, "disk_usage", lambda _p: _DiskUsage(1024**4, 0, 1024**4))


@pytest.fixture
def config(tmp_path) -> Config:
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


def _noise(size: int, seed: int) -> bytes:
    return random.Random(seed).randbytes(size)


def _two_volumes(tmp_path: Path, name: str, models: dict[str, bytes]) -> list[bytes]:
    """A RAR set of two volumes holding `models` in their order, each
    file with the same date."""
    work = tmp_path / f"work-{name}"
    work.mkdir()
    for file, data in models.items():
        (work / file).write_bytes(data)
        os.utime(work / file, (1_700_000_000, 1_700_000_000))
    subprocess.run(
        ["rar", "a", "-ma5", "-m0", "-idq", "-v100k", str(tmp_path / f"{name}.rar"), *models],
        cwd=work, check=True, capture_output=True,
    )
    volumes = sorted(tmp_path.glob(f"{name}.part*.rar"))
    assert len(volumes) == 2
    return [volume.read_bytes() for volume in volumes]


def _product(tag: str, seed: int) -> dict[str, bytes]:
    """Two whole models, and one that spans the volumes."""
    return {f"{tag}_small.stl": _noise(400, seed), f"{tag}_base.stl": _noise(500, seed + 1),
            f"{tag}_big.stl": _noise(150_000, seed + 2)}


def _library(config: Config) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in config.stl_out_path.rglob("*") if p.is_file()}


@pytest.fixture
def two_posts(tmp_path, config) -> dict[str, bytes]:
    """P's volume 1 and Q's volume 2 under the plain name, the other two
    with the suffix a download manager adds."""
    p, q = _product("P", 1), _product("Q", 11)
    pv, qv = _two_volumes(tmp_path, "P", p), _two_volumes(tmp_path, "Q", q)
    downloads = {
        "Mix.part1.rar": pv[0], "Mix.part2.rar": qv[1], "Mix.part1 (1).rar": qv[0], "Mix.part2 (1).rar": pv[1],
    }
    for name, data in downloads.items():
        (config.stl_dl_path / name).write_bytes(data)
    return downloads


def test_no_volume_of_two_sets_saved_under_one_name_is_deleted(config, two_posts):
    prepared = run_dry_run(config)

    said = {up.unit.display_name: (up.needs_attention_reasons, up.notes) for up in prepared.unit_plans}
    apart = [NeedsAttentionReason.VOLUMES_APART]
    why = "“Mix.part1.rar” ends inside the file “P_big.stl”, and “Mix.part2.rar” starts inside “Q_big.stl”."
    assert said["Mix.part1"] == (apart, [why]) and said["Mix.part2"] == (apart, [why])
    # The other two are in no set by their names, and no file says they
    # are another's.
    lone = [NeedsAttentionReason.UNGROUPED_RAR_VOLUME]
    assert said["Mix.part1 (1)"][0] == lone and said["Mix.part2 (1)"][0] == lone
    page = render_dry_run_html(prepared)
    assert "Volumes do not belong together" in page and "Volumes of different archives have the same name." in page

    run_batch(config)

    assert {p.name: p.read_bytes() for p in config.stl_dl_path.iterdir()} == two_posts
    assert _library(config) == {}


def test_the_volumes_put_in_one_pack_set_each_are_imported(config, two_posts):
    """What the row says to do: each set's own volumes in one pack set."""
    ids = {up.unit.display_name: up.unit.unit_id for up in run_dry_run(config).unit_plans}
    for pack, volumes in {"P": ("Mix.part1", "Mix.part2 (1)"), "Q": ("Mix.part1 (1)", "Mix.part2")}.items():
        for volume in volumes:
            pack_sets.set_for(config.config_path, unit_id=ids[volume], name=pack, source_name=f"{volume}.rar")

    run_batch(config)

    assert _library(config) == _product("P", 1) | _product("Q", 11)
    assert list(config.stl_dl_path.iterdir()) == []


def test_two_loosely_named_volumes_of_two_sets_are_no_set(tmp_path, config):
    """`Mix_part1.rar`, the set its headers confirm and its name spells
    otherwise, is asked the same."""
    (config.stl_dl_path / "Mix_part1.rar").write_bytes(_two_volumes(tmp_path, "P", _product("P", 1))[0])
    (config.stl_dl_path / "Mix_part2.rar").write_bytes(_two_volumes(tmp_path, "Q", _product("Q", 11))[1])

    plans = run_dry_run(config).unit_plans

    assert [up.unit.display_name for up in plans] == ["Mix_part1", "Mix_part2"]
    assert all(up.needs_attention_reasons == [NeedsAttentionReason.VOLUMES_APART] for up in plans)


def test_a_set_only_its_extraction_tells_apart_is_kept_and_not_planned_again(tmp_path, config):
    """Two sets holding files of the same names, sizes and dates list
    alike, so the set stands until the file that crosses the boundary
    fails its checksum. The run must not file what came out, with the
    second set's models, and delete both volumes."""
    ours, theirs = _product("A", 1), _product("A", 11)
    our_volumes, their_volumes = _two_volumes(tmp_path, "P", ours), _two_volumes(tmp_path, "Q", theirs)
    downloads = {"Mix.part1.rar": our_volumes[0], "Mix.part2.rar": their_volumes[1]}
    for name, data in downloads.items():
        (config.stl_dl_path / name).write_bytes(data)
    (planned,) = run_dry_run(config).unit_plans
    assert planned.outcome is UnitOutcome.PLANNED

    report = run_batch(config)

    (result,) = report.results
    said = (
        "A_big.stl runs from one volume into the next and did not come out whole, so these volumes do not "
        "belong together. No pack was made, and every volume stays in the download folder"
    )
    assert result.outcome is RealUnitOutcome.FAILED
    assert result.needs_attention_reasons == [NeedsAttentionReason.VOLUMES_APART]
    assert result.error_detail == said
    assert "do not belong together" in render_run_report_html(report)
    assert {p.name: p.read_bytes() for p in config.stl_dl_path.iterdir()} == downloads
    assert _library(config) == {} and list(config.stl_tmp_path.iterdir()) == []

    # The next Prepare says so, and no run tries it again.
    (held,) = run_dry_run(config).unit_plans
    assert held.needs_attention_reasons == [NeedsAttentionReason.VOLUMES_APART] and held.notes == [said]
    (skipped,) = run_batch(config).results
    assert skipped.outcome is RealUnitOutcome.SKIPPED

    # Until a volume is another file.
    (config.stl_dl_path / "Mix.part2.rar").write_bytes(our_volumes[1])
    run_batch(config)

    assert _library(config) == ours
    assert list(config.stl_dl_path.iterdir()) == []
    assert volumes_apart.unit_ids(config.config_path) == set()


def test_a_file_damaged_inside_one_volume_still_leaves_a_pack(tmp_path, config):
    """Damage is not a wrong set: the file that crosses the boundary came
    out whole, so the rest is a pack with one file missing."""
    models = _product("A", 1)
    volumes = _two_volumes(tmp_path, "P", models)
    at = volumes[0].index(models["A_base.stl"])
    volumes[0] = volumes[0][:at] + bytes(b ^ 0xFF for b in volumes[0][at : at + 20]) + volumes[0][at + 20 :]
    for number, data in enumerate(volumes, start=1):
        (config.stl_dl_path / f"Mix.part{number}.rar").write_bytes(data)

    (result,) = run_batch(config).results

    assert result.outcome is RealUnitOutcome.EXTRACTED
    assert [path for path, _size, _why in result.missing_files] == ["A_base.stl"]
    assert _library(config) == {name: data for name, data in models.items() if name != "A_base.stl"}


def test_a_set_that_wants_a_password_is_not_said_to_be_two(tmp_path):
    """unrar leaves the crossing file out then too, and for a reason of
    its own: only a checksum that failed says the volumes do not fit."""
    work = tmp_path / "work"
    work.mkdir()
    (work / "big.stl").write_bytes(_noise(150_000, 3))
    subprocess.run(
        ["rar", "a", "-ma5", "-m0", "-idq", "-v100k", "-psecret", str(tmp_path / "Mix.rar"), "big.stl"],
        cwd=work, check=True, capture_output=True,
    )
    sources = tuple(
        SourceFile(name=p.name, path=p, size_bytes=p.stat().st_size, ext="rar") for p in sorted(tmp_path.glob("*.rar"))
    )
    groups, _consumed = volume_sets.group(list(sources))
    (found,) = groups.values()
    unit = IntakeUnit(
        kind=IntakeKind.MULTIPART_ARCHIVE_GROUP, display_name="Mix", sources=sources, multipart=found
    )
    (tmp_path / "out").mkdir()

    result = extract_unit(unit, tmp_path / "out", tmp_path)

    assert not result.success and not result.volumes_apart


def test_an_unreadable_record_costs_only_another_try(config):
    volumes_apart.path_for(config.config_path).write_text("{ not json")
    assert volumes_apart.load(config.config_path) == {}
    assert volumes_apart.unit_ids(config.config_path) == set()
