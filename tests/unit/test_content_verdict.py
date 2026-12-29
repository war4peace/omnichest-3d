"""A download compared with the library by content
(planning/content_verdict.py).

Every library here is real folders on disk, adopted and indexed the way
an import does it, and every download is a real archive or folder the
real scanner classifies - so a verdict is reached exactly the way a
pre-check reaches it.
"""

import json
import subprocess
import zipfile
from pathlib import Path

import pytest

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.execution import content_index
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.planning import content_verdict as verdict_mod
from omnichest3d.planning.content_verdict import land, learn_offset, strip_wrappers
from omnichest3d.planning.dryrun import run_dry_run
from omnichest3d.planning.unit_contents import ContentEntry, UnitContents
from omnichest3d.report.models import ContentMatch, ContentVerdict, NeedsAttentionReason, PackComparison, UnitOutcome
from omnichest3d.report.render import render_json

BODY = b"solid body " * 300
ARM = b"solid arm " * 200
LEG = b"solid leg " * 250
LOGO = b"\xff\xd8\xff\xe0 vendor logo " * 40


@pytest.fixture
def cfg(tmp_path) -> Config:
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
    )


def _pack(cfg, name, files: dict[str, bytes], category=UNSORTED_CATEGORY_NAME) -> Path:
    folder = cfg.stl_out_path / category / name
    for relative_path, data in files.items():
        path = folder / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return folder


def _import(cfg, *, index=True) -> None:
    """Adopt every pack folder and read it into the index - what the
    Libraries page's first two stages do."""
    reconcile_library(cfg)
    if index:
        content_index.index_library(cfg)


def _zip(path: Path, entries: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return path


def _7z(path: Path, entries: dict[str, bytes], scratch: Path) -> Path:
    scratch.mkdir()
    for name, data in entries.items():
        (scratch / name).parent.mkdir(parents=True, exist_ok=True)
        (scratch / name).write_bytes(data)
    subprocess.run(["7z", "a", str(path), "."], cwd=scratch, check=True, capture_output=True)
    return path


def _plan(cfg, name):
    report = run_dry_run(cfg)
    return next(up for up in report.unit_plans if up.unit.display_name == name)


def _notes(up) -> str:
    return "; ".join(up.notes)


# --- contained ---


def test_the_same_files_zipped_again_are_contained(cfg):
    """Today's headline gap: a rebuilt archive shares no bytes with the one
    the pack was made from, and used to be new to the tool."""
    _pack(cfg, "Dragon", {"body.stl": BODY, "arm.stl": ARM})
    _import(cfg)
    _zip(cfg.stl_dl_path / "Dragon Remastered.zip", {"Dragon/body.stl": BODY, "Dragon/arm.stl": ARM})

    up = _plan(cfg, "Dragon Remastered")

    assert up.content_verdict.verdict is ContentMatch.CONTAINED
    assert up.needs_attention_reasons == [NeedsAttentionReason.ALREADY_IN_LIBRARY]
    assert "All 2 files of this download are in the pack “Dragon” in _UNSORTED." in _notes(up)


def test_the_same_files_as_a_7z_are_contained(cfg, tmp_path):
    _pack(cfg, "Dragon", {"body.stl": BODY, "arm.stl": ARM})
    _import(cfg)
    _7z(cfg.stl_dl_path / "Dragon.7z", {"body.stl": BODY, "arm.stl": ARM}, tmp_path / "src")

    up = _plan(cfg, "Dragon")

    assert up.content_verdict.verdict is ContentMatch.CONTAINED
    # The name is the pack's own, and that is not a clash: the pack holds it.
    assert NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT not in up.needs_attention_reasons


def test_a_pack_with_more_still_contains_it(cfg):
    """A `.txt` added since, and the tool's own `_img_` previews, do not
    stop the pack holding everything the download has."""
    _pack(
        cfg,
        "Dragon",
        {"body.stl": BODY, "arm.stl": ARM, "notes.txt": b"printed at 0.05", "_img_/body.jpg": b"\xff\xd8 preview"},
    )
    _import(cfg)
    _zip(cfg.stl_dl_path / "Dragon.zip", {"body.stl": BODY, "arm.stl": ARM})

    up = _plan(cfg, "Dragon")

    assert up.content_verdict.verdict is ContentMatch.CONTAINED
    assert "which has 1 more" in _notes(up)  # the .txt; the preview is not indexed


def test_it_is_contained_under_any_name_in_any_category(cfg):
    _pack(cfg, "Wyvern", {"body.stl": BODY, "arm.stl": ARM}, category="Fantasy")
    _import(cfg)
    _zip(cfg.stl_dl_path / "totally different name.zip", {"body.stl": BODY, "arm.stl": ARM})

    up = _plan(cfg, "totally different name")

    assert up.content_verdict.verdict is ContentMatch.CONTAINED
    assert up.content_verdict.pack.name == "Wyvern"
    assert "the pack “Wyvern” in Fantasy" in _notes(up)


# --- overlap ---


def test_one_new_model_makes_it_an_overlap(cfg):
    _pack(cfg, "Dragon", {"body.stl": BODY, "arm.stl": ARM})
    _import(cfg)
    _zip(cfg.stl_dl_path / "Dragon v2.zip", {"body.stl": BODY, "arm.stl": ARM, "leg.stl": LEG})

    up = _plan(cfg, "Dragon v2")

    verdict = up.content_verdict
    assert verdict.verdict is ContentMatch.OVERLAP
    assert (verdict.pack.present, verdict.pack.only_in_download, verdict.pack.changed) == (2, 1, 0)
    assert up.needs_attention_reasons == [NeedsAttentionReason.OVERLAPS_A_PACK]
    assert up.outcome is UnitOutcome.NEEDS_ATTENTION
    assert "2 of 3 pack files exist in _UNSORTED/Dragon." in up.notes


@pytest.mark.parametrize(
    ("present", "said"),
    [
        (5, "5 of 163 pack files exist in Vehicles/Airplane - Eastwind Cobra jet."),
        (1, "1 of 163 pack files exists in Vehicles/Airplane - Eastwind Cobra jet."),
    ],
    ids=["a-pack-and-its-parts", "one-file"],
)
def test_an_overlap_is_said_by_how_much_of_it_the_pack_holds_and_where(present, said):
    """Asked: the count decides, so neither the files under the same
    name with different bytes nor the shared models' names."""
    pack = PackComparison(
        pack_id=7, name="Airplane - Eastwind Cobra jet", stl_out_path="/lib/Vehicles/Airplane - Eastwind Cobra jet",
        category="Vehicles", accepted_at="2026-10-01", present=present, present_models=present,
        only_in_download=163 - present - 32, changed=32, shared_models=("Guide.stl",),
    )
    verdict = ContentVerdict(ContentMatch.OVERLAP, compared=163, models=71, pack=pack)

    assert verdict_mod.overlap_note(verdict) == said


def test_the_same_path_with_different_bytes_counts_as_changed(cfg):
    """Lined up by what the two share: the download's `STL/` is the pack's
    `Hornboy/STL/`, so its different `arm.stl` lands on the pack's."""
    _pack(cfg, "Hornboy", {"Hornboy/STL/body.stl": BODY, "Hornboy/STL/arm.stl": ARM})
    _import(cfg)
    _zip(
        cfg.stl_dl_path / "Hornboy.zip",
        {"Wrapper/STL/body.stl": BODY, "Wrapper/STL/arm.stl": b"solid other arm " * 90, "Wrapper/STL/leg.stl": LEG},
    )

    up = _plan(cfg, "Hornboy")

    pack = up.content_verdict.pack
    assert (pack.present, pack.only_in_download, pack.changed) == (1, 1, 1)


def test_every_model_in_the_pack_but_a_new_picture_beside_it_is_an_overlap(cfg):
    """Telegram re-compresses the picture beside an archive, so a
    re-download's rarely matches - and the operator chooses."""
    _pack(cfg, "Dragon", {"body.stl": BODY, "Dragon.jpg": b"\xff\xd8 the first picture"})
    _import(cfg)
    _zip(cfg.stl_dl_path / "Dragon.zip", {"body.stl": BODY})
    (cfg.stl_dl_path / "Dragon.jpg").write_bytes(b"\xff\xd8 the picture, compressed again")

    up = _plan(cfg, "Dragon")

    pack = up.content_verdict.pack
    assert up.content_verdict.verdict is ContentMatch.OVERLAP
    # The picture lands on the pack's own `Dragon.jpg`: the same name,
    # different bytes.
    assert (pack.present_models, pack.present, pack.changed) == (1, 1, 1)


# --- filler ---

#: A distributor's padding: the same bytes dropped into every release under
#: a different made-up name each time, the way `Pop.stl`, `Board.stl` and
#: `Mira.stl` are one 406,284-byte STL in nine of stl_lib's packs.
PAD = b"solid distributor padding " * 120


def _three_releases_with_padding(cfg):
    _pack(cfg, "Galactic Armory", {"trooper.stl": BODY, "Board.stl": PAD})
    _pack(cfg, "Dovane Games", {"knight.stl": ARM, "Solo.stl": PAD})
    _pack(cfg, "Tanuki Sagat", {"sagat.stl": b"solid sagat " * 90, "bit.stl": PAD})
    _import(cfg)


def test_bytes_three_packs_hold_do_not_make_an_overlap(cfg):
    """The League Miniatures report: 45 of its models matched a pack, and
    every one was the distributor's padding."""
    _three_releases_with_padding(cfg)
    _zip(cfg.stl_dl_path / "League Miniatures.zip", {"ancient one/anc.stl": LEG, "ancient one/Pop.stl": PAD})

    up = _plan(cfg, "League Miniatures")

    verdict = up.content_verdict
    assert verdict.verdict is ContentMatch.NOTHING_IN_COMMON
    assert up.outcome is UnitOutcome.PLANNED
    assert (verdict.filler_models, verdict.filler_names) == (1, ("Pop.stl",))
    holder = next(note for note in up.notes if note.endswith(" has 1 model that many packs have."))
    assert holder.startswith("The pack “") and "” in _UNSORTED has" in holder
    assert "1 model not counted, because 3 or more packs already have this file: Pop.stl." in _notes(up)


def test_a_logo_three_packs_hold_is_not_called_filler(cfg):
    """A picture or document never counted towards an overlap, so a
    vendor's logo in every pack is not news worth a line on every row -
    the filler note is for the model files the rule set aside."""
    for name in ("One", "Two", "Three"):
        _pack(cfg, name, {f"{name}.stl": name.encode() * 500, "logo.jpeg": LOGO})
    _import(cfg)
    _zip(cfg.stl_dl_path / "Four.zip", {"four.stl": LEG, "logo.jpeg": LOGO})

    up = _plan(cfg, "Four")

    assert up.content_verdict.filler_models == 0
    assert "filler" not in _notes(up)
    assert "The pack “One” in _UNSORTED has 1 identical picture or document." in up.notes


def test_bytes_two_packs_hold_still_count(cfg):
    """The line is three: every genuine share on stl_lib is between two
    packs, and a third download of the same models is an overlap."""
    _pack(cfg, "Skellion", {"head.stl": BODY})
    _pack(cfg, "Skellion Variants", {"head.stl": BODY, "cape.stl": ARM})
    _import(cfg)
    _zip(cfg.stl_dl_path / "Skellion Deluxe.zip", {"head.stl": BODY, "sword.stl": LEG})

    up = _plan(cfg, "Skellion Deluxe")

    assert up.content_verdict.verdict is ContentMatch.OVERLAP
    assert up.content_verdict.filler_models == 0


def test_filler_never_outvotes_what_a_download_really_shares(cfg):
    """Ten copies of the padding against one real model: the verdict is
    about the pack holding the model."""
    _three_releases_with_padding(cfg)
    _pack(cfg, "League September", {"anc.stl": LEG})
    _import(cfg)
    padding = {f"hero {n}/Pop.stl": PAD for n in range(10)}
    _zip(cfg.stl_dl_path / "League October.zip", {"anc.stl": LEG, "new.stl": b"solid new " * 70, **padding})

    up = _plan(cfg, "League October")

    pack = up.content_verdict.pack
    assert up.content_verdict.verdict is ContentMatch.OVERLAP
    assert pack.name == "League September"
    assert (pack.present_models, pack.shared_models) == (1, ("anc.stl",))


def test_a_download_the_library_holds_three_times_is_still_contained(cfg):
    """Every file of it is filler by count - and it is still recognised,
    because CONTAINED needs every file wherever it is, not content."""
    for name in ("Dragon", "Dragon copy", "Dragon again"):
        _pack(cfg, name, {"body.stl": BODY, "arm.stl": ARM})
    _import(cfg)
    _zip(cfg.stl_dl_path / "Dragon download.zip", {"body.stl": BODY, "arm.stl": ARM})

    up = _plan(cfg, "Dragon download")

    assert up.content_verdict.verdict is ContentMatch.CONTAINED
    assert up.needs_attention_reasons == [NeedsAttentionReason.ALREADY_IN_LIBRARY]


# --- nothing in common ---


def test_two_files_of_one_size_with_different_crcs_do_not_match(cfg):
    """The Hornboy case: `Cigarette.stl` and `left_leg.stl` are both
    14,999,884 bytes and nothing else alike."""
    _pack(cfg, "Hornboy", {"left_leg.stl": b"A" * 4096})
    _import(cfg)
    _zip(cfg.stl_dl_path / "Hornboy.zip", {"Cigarette.stl": b"B" * 4096})

    up = _plan(cfg, "Hornboy")

    assert up.content_verdict.verdict is ContentMatch.NOTHING_IN_COMMON
    assert up.content_verdict.pack is None
    assert NeedsAttentionReason.DESTINATION_COLLISION_STL_OUT in up.needs_attention_reasons
    assert "The pack “Hornboy”, added on " in _notes(up)
    assert "has none of the files of this download" in _notes(up)


def test_a_shared_logo_alone_is_nothing_in_common(cfg):
    """A vendor's logo is in 81 of stl_lib's 339 packs. Sharing it says
    nothing, and a new release is planned without a question."""
    _pack(cfg, "Last Month's Release", {"body.stl": BODY, "logo.jpeg": LOGO})
    _import(cfg)
    _zip(cfg.stl_dl_path / "This Month's Release.zip", {"leg.stl": LEG, "logo.jpeg": LOGO})

    up = _plan(cfg, "This Month's Release")

    assert up.content_verdict.verdict is ContentMatch.NOTHING_IN_COMMON
    assert up.outcome is UnitOutcome.PLANNED
    assert "The pack “Last Month's Release” in _UNSORTED has 1 identical picture or document." in up.notes


def test_a_download_no_pack_holds_anything_of_has_no_note_saying_so(cfg):
    """No note says "none of its N files are in any pack in the
    library". Nor its one-file form."""
    _pack(cfg, "Dragon", {"body.stl": BODY})
    _import(cfg)
    _zip(cfg.stl_dl_path / "Knight.zip", {"Knight/leg.stl": LEG, "Knight/arm.stl": ARM})
    _zip(cfg.stl_dl_path / "Pawn.zip", {"pawn.stl": b"solid pawn " * 90})

    report = run_dry_run(cfg)

    for name in ("Knight", "Pawn"):
        up = next(up for up in report.unit_plans if up.unit.display_name == name)
        assert up.content_verdict.verdict is ContentMatch.NOTHING_IN_COMMON
        assert up.notes == []


def test_a_pack_holding_only_its_pictures_is_said_in_a_short_sentence(cfg):
    """A short sentence: *"Pack" in Household holds 2 identical picture(s)
    or document(s)*."""
    caddy = "Kitchen Tray Caddy with Drainage Ledge (Grid)"
    readme = b"print it upright " * 40
    _pack(cfg, caddy, {"caddy.stl": BODY, "logo.jpeg": LOGO, "readme.txt": readme}, "Household")
    _import(cfg)
    _zip(cfg.stl_dl_path / "Soap Dish.zip", {"dish.stl": LEG, "logo.jpeg": LOGO, "readme.txt": readme})

    up = _plan(cfg, "Soap Dish")

    assert up.content_verdict.verdict is ContentMatch.NOTHING_IN_COMMON
    assert up.notes == [f"The pack “{caddy}” in Household has 2 identical pictures or documents."]


def test_a_pack_of_the_same_name_in_another_category_is_a_neighbour(cfg):
    """Allowed, and said."""
    _pack(cfg, "Hornboy", {"Hornboy.3mf": b"a 3mf" * 500}, category="Movies and TV")
    _import(cfg)
    _zip(cfg.stl_dl_path / "Hornboy.zip", {"Cigarette.stl": BODY})

    up = _plan(cfg, "Hornboy")

    assert up.outcome is UnitOutcome.PLANNED
    assert (
        "Movies and TV also has a pack called “Hornboy”, which has none of the files of this download."
    ) in _notes(up)


# --- what the pre-check reads first ---


def test_a_same_named_pack_no_pass_has_read_is_read_on_the_spot(cfg):
    """One adopted after the import: without this it could only ever look
    like it had nothing in common."""
    _pack(cfg, "Dragon", {"body.stl": BODY})
    _import(cfg, index=False)
    _zip(cfg.stl_dl_path / "Dragon.zip", {"body.stl": BODY})

    up = _plan(cfg, "Dragon")

    assert up.content_verdict.verdict is ContentMatch.CONTAINED
    conn = library_db.connect(cfg.config_path)
    assert conn.execute("SELECT files_indexed_at FROM packs").fetchone()[0] is not None
    conn.close()


def test_an_edit_inside_a_folder_download_is_seen(cfg):
    """A folder's own timestamp does not move when a file inside it is
    rewritten, so nothing keyed on it may decide - the fast path is not
    taken for a folder."""
    from omnichest3d.execution.runner import run_batch

    folder = cfg.stl_dl_path / "Dragon"
    folder.mkdir()
    (folder / "body.stl").write_bytes(BODY)
    run_batch(cfg)
    # The same names and sizes again, one byte different.
    folder.mkdir()
    (folder / "body.stl").write_bytes(BODY[:-1] + b"!")

    up = _plan(cfg, "Dragon")

    assert NeedsAttentionReason.ALREADY_IN_LIBRARY not in up.needs_attention_reasons
    assert up.content_verdict.verdict is ContentMatch.NOTHING_IN_COMMON


def test_a_file_that_could_not_be_read_keeps_it_from_being_contained(cfg, monkeypatch):
    _pack(cfg, "Dragon", {"body.stl": BODY})
    _import(cfg)
    folder = cfg.stl_dl_path / "Dragon"
    folder.mkdir()
    (folder / "body.stl").write_bytes(BODY)
    real = verdict_mod.unit_contents

    def one_unreadable(unit, conn=None, *, tally=None):
        contents = real(unit, conn, tally=tally)
        # A second file, known only by its size: what unit_contents keeps
        # for one it could not read.
        return UnitContents(entries=(*contents.entries, ContentEntry("arm.stl", len(ARM), None, None)), sidecars=())

    monkeypatch.setattr(verdict_mod, "unit_contents", one_unreadable)

    up = _plan(cfg, "Dragon")

    assert up.content_verdict.verdict is ContentMatch.OVERLAP
    assert up.content_verdict.unknown == 1
    assert "1 file could not be read, so this download does not count as already in the library." in _notes(up)


def test_an_empty_file_is_not_compared(cfg):
    _pack(cfg, "Dragon", {"body.stl": BODY})
    _import(cfg)
    _zip(cfg.stl_dl_path / "Dragon.zip", {"body.stl": BODY, "EMPTY.txt": b""})

    up = _plan(cfg, "Dragon")

    assert up.content_verdict.verdict is ContentMatch.CONTAINED
    assert "1 empty file not compared." in _notes(up)


def test_the_listings_of_downloads_that_left_are_pruned(cfg):
    _zip(cfg.stl_dl_path / "Dragon.zip", {"body.stl": BODY})
    _zip(cfg.stl_dl_path / "Wyvern.zip", {"arm.stl": ARM})
    conn = library_db.connect(cfg.config_path)
    library_db.initialize_schema(conn)
    run_dry_run(cfg)
    assert conn.execute("SELECT COUNT(*) FROM source_contents").fetchone()[0] == 2

    (cfg.stl_dl_path / "Wyvern.zip").unlink()
    run_dry_run(cfg)

    assert conn.execute("SELECT COUNT(*) FROM source_contents").fetchone()[0] == 1
    conn.close()


def test_the_json_report_carries_every_count(cfg):
    _pack(cfg, "Dragon", {"body.stl": BODY})
    _import(cfg)
    _zip(cfg.stl_dl_path / "Dragon v2.zip", {"body.stl": BODY, "leg.stl": LEG})

    report = run_dry_run(cfg)
    (unit,) = json.loads(render_json(report))["unit_plans"]

    assert unit["content"]["verdict"] == "overlap"
    assert unit["content"]["pack"]["name"] == "Dragon"
    assert (unit["content"]["pack"]["present"], unit["content"]["pack"]["only_in_download"]) == (1, 1)


# --- lining a download up with a pack ---


def test_compaction_strips_the_folders_everything_is_wrapped_in():
    assert strip_wrappers(["A/B/x.stl", "A/B/y/z.stl"]) == ["x.stl", "y/z.stl"]
    assert strip_wrappers(["A/x.stl", "B/y.stl"]) == ["A/x.stl", "B/y.stl"]
    assert strip_wrappers(["A/x.stl", "top.txt"]) == ["A/x.stl", "top.txt"]


def test_the_layout_is_learned_from_the_files_both_hold():
    offset = learn_offset(
        [("STL/body.stl", ["Hornboy/STL/body.stl"]), ("STL/arm.stl", ["Hornboy/STL/arm.stl"])]
    )

    assert offset == ("", "Hornboy")
    assert land("STL/leg.stl", offset) == "Hornboy/STL/leg.stl"
    assert land("x.stl", learn_offset([("Sup/x.stl", ["x.stl"])])) == "x.stl"
    assert land("Sup/y.stl", ("Sup", "")) == "y.stl"


def test_the_same_bytes_under_another_name_say_nothing_about_layout():
    assert learn_offset([("a.stl", ["renamed.stl"])]) is None


def test_a_folder_download_is_never_answered_from_a_cache(cfg, monkeypatch):
    """The fast path's cache is keyed on the folder's own mtime."""
    from omnichest3d.planning import library_match

    folder = cfg.stl_dl_path / "Dragon"
    folder.mkdir()
    (folder / "body.stl").write_bytes(BODY)
    calls = []
    monkeypatch.setattr(
        library_match.library_db, "get_cached_source_hash", lambda *a: calls.append(a) or None
    )

    conn = library_db.connect(cfg.config_path)
    library_db.initialize_schema(conn)
    conn.close()
    run_dry_run(cfg)

    assert calls == []
