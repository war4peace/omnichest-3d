"""RAR volumes whose names do not say they are one set: joined on their
own headers when their names differ only by a download manager's " (N)",
or when the operator put them in one pack set, and extracted through
links unrar can follow.

The sets are real, built once by `rar` (rar_volume_fixtures/
make_fixtures.sh) and read here by unrar alone:

    tithe.part1.rar  readme.txt, Fusilier-PoseA.stl -->
    tithe.part2.rar  Fusilier-PoseA.stl <--, Fusilier-PoseB.stl -->
    tithe.part3.rar  Fusilier-PoseB.stl <--
    other.partN.rar  the same names, each model 500 bytes longer
    whole.rar        an ordinary archive, not a volume
"""

import random
import shutil
import zipfile
from pathlib import Path

import pytest

from omnichest3d.config import Config
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.discovery.models import ArchiveConvention, IntakeKind, IntakeUnit, SourceFile, unit_id_of
from omnichest3d.discovery.multipart import build_multipart_group
from omnichest3d.discovery.rar_volume_chain import NotAChain, VolumeChain, verify_chain, without_download_suffix
from omnichest3d.discovery.scanner import scan_stl_dl
from omnichest3d.execution import content_index, containment, dispatch
from omnichest3d.execution.dispatch import extract_unit
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.runner import run_batch
from omnichest3d.planning import pack_sets
from omnichest3d.planning.dryrun import run_dry_run
from omnichest3d.report.models import NeedsAttentionReason, UnitOutcome

from tests.unit.test_rar_volume_header import _rar4

FIXTURES = Path(__file__).parent / "rar_volume_fixtures"
SIZE = {"tithe": 12000, "other": 12500}


def _model(set_name: str, name: str) -> bytes:
    """The bytes make_fixtures.sh put in the set, rebuilt from its seed."""
    rng = random.Random(1 if set_name == "tithe" else 2)
    a = bytes(rng.getrandbits(8) for _ in range(SIZE[set_name]))
    b = bytes(rng.getrandbits(8) for _ in range(SIZE[set_name]))
    return {"Fusilier-PoseA.stl": a, "Fusilier-PoseB.stl": b}[name]


def _source(path: Path) -> SourceFile:
    return SourceFile(name=path.name, path=path, size_bytes=path.stat().st_size, ext="rar")


def _put(folder: Path, fixture: str, name: str) -> Path:
    target = folder / name
    shutil.copyfile(FIXTURES / fixture, target)
    return target


def _tithe(folder: Path, names=("Tithe.rar", "Tithe (2).rar", "Tithe (3).rar")) -> list[Path]:
    return [_put(folder, f"tithe.part{n}.rar", name) for n, name in enumerate(names, start=1) if name]


@pytest.fixture
def config(tmp_path) -> Config:
    for sub in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / sub).mkdir()
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=0.0,
        free_space_safety_margin=1.0,
        render_after_run=False,
    )


# --- the chain, as the files state it ---


def test_three_volumes_saved_under_one_name_are_one_chain(tmp_path):
    chain = verify_chain([_source(p) for p in _tithe(tmp_path)])

    assert isinstance(chain, VolumeChain)
    assert [p.name for p in chain.parts] == ["Tithe.rar", "Tithe (2).rar", "Tithe (3).rar"]
    assert chain.spanning == ("Fusilier-PoseA.stl", "Fusilier-PoseB.stl")


def test_the_headers_order_the_chain_not_the_arrival(tmp_path):
    """A last-in-first-out queue can save volume 2 first, under the plain
    name - the " (N)" is arrival order, not volume order."""
    paths = _tithe(tmp_path, names=("Tithe (2).rar", "Tithe.rar", "Tithe (3).rar"))

    chain = verify_chain([_source(p) for p in reversed(paths)])

    assert [p.name for p in chain.parts] == ["Tithe (2).rar", "Tithe.rar", "Tithe (3).rar"]


def test_two_copies_of_one_volume_are_not_a_chain(tmp_path):
    a = _put(tmp_path, "tithe.part1.rar", "Tithe.rar")
    b = _put(tmp_path, "tithe.part1.rar", "Tithe (2).rar")

    assert verify_chain([_source(a), _source(b)]) == NotAChain("Tithe.rar and Tithe (2).rar are both volume 1")


def test_a_gap_is_not_a_chain(tmp_path):
    paths = _tithe(tmp_path, names=("Tithe.rar", "", "Tithe (3).rar"))

    assert verify_chain([_source(p) for p in paths]) == NotAChain("volume 2 is not here")


def test_a_last_volume_that_ends_mid_file_is_not_the_last(tmp_path):
    paths = _tithe(tmp_path, names=("Tithe.rar", "Tithe (2).rar", ""))

    why = verify_chain([_source(p) for p in paths]).why

    assert why == "Tithe (2).rar ends part-way through a file, so a volume after it is not here"


def test_another_sets_volume_whose_number_fits_is_refused_at_the_boundary(tmp_path):
    """Numbers alone would join these. The file crossing from volume 2
    into 3 is not the same file on both sides."""
    a = _put(tmp_path, "tithe.part1.rar", "Tithe.rar")
    b = _put(tmp_path, "tithe.part2.rar", "Tithe (2).rar")
    c = _put(tmp_path, "other.part3.rar", "Tithe (3).rar")

    why = verify_chain([_source(p) for p in (a, b, c)]).why

    assert why == (
        "“Tithe (2).rar” ends inside the file “Pack/Fusilier-PoseB.stl”, "
        "and “Tithe (3).rar” starts inside “Pack/Fusilier-PoseB.stl”."
    )


def test_a_rar4_volume_is_never_joined(tmp_path):
    """RAR4 records no volume number, so nothing in the files orders it."""
    a = _put(tmp_path, "tithe.part1.rar", "Tithe.rar")
    b = tmp_path / "Tithe (2).rar"
    b.write_bytes(_rar4(main_flags=0x0001))

    assert verify_chain([_source(a), _source(b)]) == NotAChain("Tithe (2).rar is not a numbered RAR5 volume")


def test_a_volume_still_arriving_is_not_a_chain(tmp_path):
    paths = _tithe(tmp_path)
    paths[1].write_bytes(paths[1].read_bytes()[:6000])

    assert verify_chain([_source(p) for p in paths]) == NotAChain("Tithe (2).rar could not be listed to its end")


@pytest.mark.parametrize(
    "stem, base",
    [
        ("Tithe (2)", "Tithe"),
        ("Tithe(12)", "Tithe"),
        ("Order of the Black Verdict – Part 2 – The Tithe (2)", "Order of the Black Verdict – Part 2 – The Tithe"),
        ("Tithe", "Tithe"),
        ("Tithe (v2) extra", "Tithe (v2) extra"),
        ("Tithe (2024)", "Tithe (2024)"),  # four digits is a year, not a copy
    ],
)
def test_only_a_download_managers_suffix_is_dropped(stem, base):
    assert without_download_suffix(stem) == base


# --- the scan ---


def test_the_scan_joins_them_with_the_picture_named_after_the_first(tmp_path):
    _tithe(tmp_path)
    (tmp_path / "Tithe.jpg").write_bytes(b"\xff\xd8\xff\xe0 a picture")

    (unit,) = scan_stl_dl(tmp_path)

    assert unit.kind is IntakeKind.MULTIPART_ARCHIVE_GROUP
    assert unit.display_name == "Tithe"
    assert [s.name for s in unit.sources] == ["Tithe.rar", "Tithe (2).rar", "Tithe (3).rar"]
    assert unit.multipart.needs_volume_links and unit.multipart.is_complete
    assert [c.file.name for c in unit.cover_images] == ["Tithe.jpg"]
    assert unit.multipart.joined_because == (
        "These 3 files are the volumes of one archive. Their names differ only by a number such as (2)."
    )


def test_one_archive_downloaded_twice_stays_two_archives(tmp_path):
    _put(tmp_path, "whole.rar", "Whole.rar")
    _put(tmp_path, "whole.rar", "Whole (2).rar")

    units = scan_stl_dl(tmp_path)

    assert sorted(u.display_name for u in units) == ["Whole", "Whole (2)"]
    assert all(u.kind is IntakeKind.SINGLE_ARCHIVE for u in units)


def test_volumes_that_are_not_one_chain_stay_as_they_were(tmp_path):
    _tithe(tmp_path, names=("Tithe.rar", "", "Tithe (3).rar"))

    units = scan_stl_dl(tmp_path)

    assert sorted((u.kind.value, u.display_name) for u in units) == [
        ("single_archive", "Tithe"),
        ("single_archive", "Tithe (3)"),
    ]


def test_a_plain_archive_beside_the_volumes_of_its_name_is_left_alone(tmp_path):
    _put(tmp_path, "whole.rar", "Tithe (3).rar")
    _tithe(tmp_path, names=("Tithe.rar", "Tithe (2).rar", ""))
    _put(tmp_path, "tithe.part3.rar", "Tithe (4).rar")

    units = scan_stl_dl(tmp_path)

    joined = next(u for u in units if u.multipart)
    assert [s.name for s in joined.sources] == ["Tithe.rar", "Tithe (2).rar", "Tithe (4).rar"]
    assert [u.display_name for u in units if not u.multipart] == ["Tithe (3)"]


def _in_a_set(names, set_name):
    return {unit_id_of((SourceFile(name=n, path=Path(n), size_bytes=0, ext="rar"),)): set_name for n in names}


def test_volumes_named_unrelatedly_are_joined_by_the_pack_set_they_are_in(tmp_path):
    names = ("Fusiliers.rar", "The Tithe continued.rar", "last bit.rar")
    _tithe(tmp_path, names=names)

    (unit,) = scan_stl_dl(tmp_path, volume_sets=_in_a_set(names, "The Tithe"))

    assert unit.display_name == "The Tithe"
    assert [s.name for s in unit.sources] == list(names)
    assert unit.multipart.needs_volume_links
    assert unit.multipart.joined_because == (
        "These 3 files are the volumes of one archive. You put them in the pack set “The Tithe”."
    )


def test_a_pack_set_proves_nothing_the_headers_do_not(tmp_path):
    a = _put(tmp_path, "tithe.part1.rar", "A.rar")
    b = _put(tmp_path, "other.part2.rar", "B.rar")
    c = _put(tmp_path, "tithe.part3.rar", "C.rar")

    units = scan_stl_dl(tmp_path, volume_sets=_in_a_set([p.name for p in (a, b, c)], "The Tithe"))

    assert all(u.kind is IntakeKind.SINGLE_ARCHIVE for u in units) and len(units) == 3


def test_an_ordinary_archive_in_the_set_stays_a_member_of_its_own(tmp_path):
    names = ("Fusiliers.rar", "Continued.rar", "End.rar")
    _tithe(tmp_path, names=names)
    _put(tmp_path, "whole.rar", "Renders.rar")

    units = scan_stl_dl(tmp_path, volume_sets=_in_a_set([*names, "Renders.rar"], "The Tithe"))

    assert sorted((u.kind.value, u.display_name) for u in units) == [
        ("multipart_archive_group", "The Tithe"),
        ("single_archive", "Renders"),
    ]


# --- extracting, and proving, through links ---


def _joined(folder: Path, fixtures=("tithe.part1.rar", "tithe.part2.rar", "tithe.part3.rar")) -> IntakeUnit:
    names = ("T.rar", "T (2).rar", "T (3).rar")
    parts = [_put(folder, fixture, name) for fixture, name in zip(fixtures, names, strict=True)]
    group = build_multipart_group(
        ArchiveConvention.PART_N_RAR, "T", [(n, _source(p)) for n, p in enumerate(parts, start=1)],
        header_confirmed=True, needs_volume_links=True,
    )
    return IntakeUnit(
        kind=IntakeKind.MULTIPART_ARCHIVE_GROUP, display_name="T", sources=group.parts, multipart=group,
        total_size_bytes=sum(p.size_bytes for p in group.parts),
    )


def test_a_joined_set_extracts_whole_through_links(tmp_path):
    (tmp_path / "dl").mkdir()
    unit = _joined(tmp_path / "dl")

    result = extract_unit(unit, tmp_path / "out", tmp_path / "scratch")

    assert result.success, result.error_detail
    for name in ("Fusilier-PoseA.stl", "Fusilier-PoseB.stl"):
        assert (tmp_path / "out" / "Pack" / name).read_bytes() == _model("tithe", name)
    assert sorted(p.name for p in (tmp_path / "dl").iterdir()) == ["T (2).rar", "T (3).rar", "T.rar"]


def test_without_links_unrar_could_not_have_followed_those_names(tmp_path):
    """What the links are for: the same set, handed to unrar as named."""
    from omnichest3d.execution.archive_tools import extract_rar

    (tmp_path / "dl").mkdir()
    unit = _joined(tmp_path / "dl")

    assert not extract_rar(unit.multipart.parts[0].path, tmp_path / "out", 60).success


def test_a_joined_set_that_fails_keeps_nothing(tmp_path, monkeypatch):
    """No partial accept for a set the tool joined itself. One that fails
    on the file crossing a boundary is two sets; one that fails on
    another file may still have been joined wrongly."""
    (tmp_path / "dl").mkdir()
    unit = _joined(tmp_path / "dl", fixtures=("tithe.part1.rar", "tithe.part2.rar", "other.part3.rar"))

    result = extract_unit(unit, tmp_path / "out", tmp_path / "scratch")

    assert not result.success and result.volumes_apart
    assert "these volumes do not belong together" in result.error_detail

    monkeypatch.setattr(dispatch, "_failed_across_a_boundary", lambda parts, dest_dir: "")
    result = extract_unit(unit, tmp_path / "out 2", tmp_path / "scratch")

    assert not result.success and not result.volumes_apart
    assert "joined by their own headers, so nothing is kept" in result.error_detail


def test_a_joined_set_is_proven_through_links(tmp_path, config):
    pack = config.stl_out_path / UNSORTED_CATEGORY_NAME / "T"
    (pack / "Pack").mkdir(parents=True)
    (pack / "Pack" / "readme.txt").write_text("printed at 0.05 mm\n")
    for name in ("Fusilier-PoseA.stl", "Fusilier-PoseB.stl"):
        (pack / "Pack" / name).write_bytes(_model("tithe", name))
    reconcile_library(config)
    content_index.index_library(config)
    from omnichest3d import library_db

    conn = library_db.connect(config.config_path)
    pack_id = conn.execute("SELECT id FROM packs").fetchone()[0]
    proof = containment.prove_contained(conn, _joined(config.stl_dl_path), pack_id, pack, timeout_seconds=60)
    conn.close()

    assert proof.proven and proof.files == 3


# --- the pre-check and the run ---


def test_such_a_set_is_planned_as_one_pack_and_is_spent(config):
    """The Frostcraft report: both volumes typed into one pack set, with
    names that differ by " (2)". Joined, the set holds nothing else, so it
    is spent - not a set of one archive held for a sibling."""
    names = ("Tithe.rar", "Tithe (2).rar", "Tithe (3).rar")
    _tithe(config.stl_dl_path, names=names)
    for name in names:
        uid = unit_id_of((SourceFile(name=name, path=Path(name), size_bytes=0, ext="rar"),))
        pack_sets.set_for(config.config_path, unit_id=uid, name="Frostcraft Tithe", source_name=name)

    report = run_dry_run(config)

    (plan,) = report.unit_plans
    assert plan.outcome is UnitOutcome.PLANNED, plan.needs_attention_reasons
    assert plan.pack_set == "" and report.pack_sets == []
    assert any(note.startswith("These 3 files are the volumes of one archive.") for note in plan.notes)


def test_a_set_that_holds_more_than_the_volumes_keeps_the_joined_archive(config):
    names = ("Fusiliers.rar", "Continued.rar", "End.rar")
    _tithe(config.stl_dl_path, names=names)
    with zipfile.ZipFile(config.stl_dl_path / "Renders.zip", "w") as zf:
        zf.writestr("render.stl", b"solid render " * 50)
    ids = _in_a_set(names, "The Tithe")
    ids[unit_id_of((SourceFile(name="Renders.zip", path=Path("x"), size_bytes=0, ext="zip"),))] = "The Tithe"
    for uid, name in ids.items():
        pack_sets.set_for(config.config_path, unit_id=uid, name=name, source_name="x")

    report = run_dry_run(config)

    (plan_set,) = report.pack_sets
    assert plan_set.ready and plan_set.archive_count == 2
    assert {up.unit.display_name for up in report.unit_plans if up.pack_set} == {"The Tithe", "Renders"}


def test_a_run_makes_one_pack_of_the_joined_set_and_forgets_the_volumes(config):
    names = ("Tithe.rar", "Tithe (2).rar", "Tithe (3).rar")
    _tithe(config.stl_dl_path, names=names)
    uid = unit_id_of((SourceFile(name="Tithe (2).rar", path=Path("x"), size_bytes=0, ext="rar"),))
    pack_sets.set_for(config.config_path, unit_id=uid, name="Stale", source_name="Tithe (2).rar")

    report = run_batch(config)

    (result,) = report.results
    assert result.outcome.value == "extracted", result
    pack = config.stl_out_path / UNSORTED_CATEGORY_NAME / "Tithe"
    for name in ("Fusilier-PoseA.stl", "Fusilier-PoseB.stl"):
        # The set's one wrapper folder, Pack/, compacted away as for any pack.
        assert (pack / name).read_bytes() == _model("tithe", name)
    assert list(config.stl_dl_path.iterdir()) == []
    assert pack_sets.load(config.config_path) == {}


def test_a_lone_volume_is_still_said_to_be_one(config):
    _put(config.stl_dl_path, "tithe.part2.rar", "Tithe (2).rar")

    (plan,) = run_dry_run(config).unit_plans

    assert plan.needs_attention_reasons == [NeedsAttentionReason.UNGROUPED_RAR_VOLUME]
