"""A library's pack renames, worked out from the switches its admin
chose.

Reading only: what each pack would be called, the renames that cannot be
made and why, and what each rule does on its own. The names are one
library's own.
"""

from __future__ import annotations

from pathlib import Path

from tests.unit.test_library_walks import _config, _pack
from tests.unit.test_library_writers import _conn
from omnichest3d import library_db, library_folders
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.library_folders import LibraryFolder
from omnichest3d.naming.marketing_strings import load_default
from omnichest3d.naming.sanitize import NameRule
from omnichest3d.planning import pack_renames
from omnichest3d.planning.pack_renames import DEFAULT_RULES, PackFolder, rule_counts, work_out

ROOT = "/mnt/Models"


def _packs(*entries: tuple[str, str]) -> list[PackFolder]:
    return [
        PackFolder(pack_id=index, category=category, path=f"{ROOT}/{category}/{name}")
        for index, (category, name) in enumerate(entries, start=1)
    ]


def _renamed(result) -> dict[str, str]:
    return {rename.old_name: rename.new_name for rename in result.renames}


def test_the_defaults_are_every_rule():
    """Every rule but the hyphens at first; the hyphens too since their
    switch keeps a spaced ` - `: "It was off because it touched too many
    packs that shouldn't have been touched"."""
    assert DEFAULT_RULES == frozenset(NameRule)


def test_a_pack_is_renamed_by_the_switched_on_rules_and_says_which():
    packs = _packs(
        ("Gambrel", "Isaac_Curtis"),
        ("Sorix3D", "HRD 3D Studio - Vosh The Stampede"),
        ("Fantasy", "Sea-grub-destroyer-by-Mordike"),
    )
    result = work_out(packs, load_default(), DEFAULT_RULES)

    assert _renamed(result) == {
        "Isaac_Curtis": "Isaac Curtis",
        "Sea-grub-destroyer-by-Mordike": "Sea grub destroyer by Mordike",
    }
    assert [(r.category, r.rules) for r in result.renames] == [
        ("Gambrel", (NameRule.UNDERSCORES,)),
        ("Fantasy", (NameRule.HYPHENS,)),
    ]
    assert result.packs == 3
    assert result.clashes == result.unusable == ()

    without = work_out(packs, load_default(), DEFAULT_RULES - {NameRule.HYPHENS})
    assert _renamed(without) == {"Isaac_Curtis": "Isaac Curtis"}


def test_a_name_another_pack_in_the_category_has_is_not_taken():
    packs = _packs(("Gambrel", "Hollow Kettle"), ("Gambrel", "Hollow Kettle (2)"))
    result = work_out(packs, load_default(), DEFAULT_RULES)

    assert result.renames == ()
    [clash] = result.clashes
    assert (clash.rename.old_name, clash.rename.new_name) == ("Hollow Kettle (2)", "Hollow Kettle")
    assert clash.holders == ((1, "Hollow Kettle"),)


def test_two_packs_that_would_take_one_name_both_keep_theirs():
    """Which of them should have it is a person's decision: only 2 of one
    library's 42 clashing pairs hold the same model files."""
    packs = _packs(("Adult", "Lady_Derby"), ("Adult", "Lady+Derby"))
    result = work_out(packs, load_default(), DEFAULT_RULES)

    assert result.renames == ()
    assert {clash.rename.old_name: clash.holders for clash in result.clashes} == {
        "Lady_Derby": ((2, "Lady+Derby"),),
        "Lady+Derby": ((1, "Lady_Derby"),),
    }


def test_names_are_compared_without_their_case():
    """A Windows disk cannot hold `David Bowen` and `DAVID BOWEN` side
    by side; 14 such pairs already sit in one library."""
    packs = _packs(("_UNSORTED", "David Bowen"), ("_UNSORTED", "DAVID_BOWEN"), ("Sorix3D", "SAKURA NO UMI STL"))
    packs.append(PackFolder(pack_id=9, category="Sorix3D", path=f"{ROOT}/Sorix3D/sakura no umi"))
    result = work_out(packs, load_default(), DEFAULT_RULES)

    assert result.renames == ()
    assert {clash.rename.old_name for clash in result.clashes} == {"DAVID_BOWEN", "SAKURA NO UMI STL"}


def test_a_rename_changing_only_capitals_beside_its_own_pair_is_made():
    """`MINIATURES` was kept beside `miniatures`, a pair a Windows disk
    cannot hold side by side already, which the rename to `Miniatures`
    leaves as it is. One that would make a pair, or take the very name,
    is still not made."""
    packs = _packs(
        ("_UNSORTED", "MINIATURES"),
        ("_UNSORTED", "miniatures"),
        ("Movies and TV", "BREAKING BUD"),
        ("Movies and TV", "breaking bud"),
        ("Marvel", "Black wagon stl"),
        ("Marvel", "Black Wagon"),
    )
    result = work_out(packs, load_default(), DEFAULT_RULES)

    assert _renamed(result) == {"MINIATURES": "Miniatures", "BREAKING BUD": "Breaking Bud"}
    [clash] = result.clashes
    assert (clash.rename.old_name, clash.holders) == ("Black wagon stl", ((6, "Black Wagon"),))
    assert clash.holder_groups == ((pack_renames.OTHER_CAPITALS, ((6, "Black Wagon"),)),)

    packs.append(PackFolder(pack_id=7, category="_UNSORTED", path=f"{ROOT}/_UNSORTED/Miniatures"))
    result = work_out(packs, load_default(), DEFAULT_RULES)

    assert "MINIATURES" not in _renamed(result)
    taken = {clash.rename.old_name: clash.holder_groups for clash in result.clashes}
    assert taken["MINIATURES"] == ((pack_renames.HAS, ((7, "Miniatures"),)),)


def test_a_clash_says_how_each_other_pack_stops_it():
    """Another pack has the very name, has it in other capitals, or is
    given it too - each said its own way."""
    packs = _packs(
        ("_UNSORTED", "Spider_Suit"),
        ("_UNSORTED", "Spider+Suit"),
        ("_UNSORTED", "spider suit"),
        ("_UNSORTED", "Spider Suit"),
    )
    [first, *_] = work_out(packs, load_default(), DEFAULT_RULES).clashes

    assert first.rename.old_name == "Spider_Suit"
    assert first.holder_groups == (
        (pack_renames.HAS, ((4, "Spider Suit"),)),
        (pack_renames.OTHER_CAPITALS, ((3, "spider suit"),)),
        (pack_renames.ALSO_GIVEN, ((2, "Spider+Suit"),)),
    )


def test_a_name_is_unique_within_its_category_only():
    packs = _packs(("Gambrel", "Isaac Curtis"), ("Movies and TV", "Isaac_Curtis"))
    assert _renamed(work_out(packs, load_default(), DEFAULT_RULES)) == {"Isaac_Curtis": "Isaac Curtis"}


def test_a_case_only_rename_is_a_rename():
    """149 of them at the defaults on a library of 1.2 million files,
    all rule 14 - and on the share, a real rename."""
    result = work_out(_packs(("Movies and TV", "TARGARYEN")), load_default(), DEFAULT_RULES)
    assert _renamed(result) == {"TARGARYEN": "Targaryen"}


def test_a_name_the_rules_cannot_make_a_folder_of_keeps_its_name():
    packs = _packs(("_UNSORTED", "@tridrob"), ("_UNSORTED", "@tridrob.hidden"))
    result = work_out(packs, load_default(), DEFAULT_RULES)

    assert result.renames == ()
    reasons = {item.rename.old_name: item.reason for item in result.unusable}
    assert set(reasons) == {"@tridrob", "@tridrob.hidden"}
    assert "empty" in reasons["@tridrob"]
    assert "dot" in reasons["@tridrob.hidden"]


def test_a_leading_underscore_is_kept():
    result = work_out(_packs(("Household", "_Wall_Hooks")), load_default(), DEFAULT_RULES)
    assert _renamed(result) == {"_Wall_Hooks": "_Wall Hooks"}


def test_each_rule_on_its_own_counts_its_packs_with_a_few_of_them():
    packs = _packs(
        ("Gambrel", "Isaac_Curtis"),
        ("Gambrel", "Sumerian+Temple"),
        ("Gambrel", "Octopus_Basket_STLs"),
        ("Gambrel", "Spider_Base"),
        ("Fantasy", "CHRISTMAS SNOWBALLS"),
    )
    counts = {count.rule: count for count in rule_counts(packs, load_default())}

    assert list(counts) == list(NameRule)
    assert counts[NameRule.UNDERSCORES].packs == 4
    assert len(counts[NameRule.UNDERSCORES].examples) == pack_renames.EXAMPLES_PER_RULE
    assert counts[NameRule.STL_SUFFIX].examples == (("Octopus_Basket_STLs", "Octopus_Basket"),)
    assert counts[NameRule.SHOUTED].examples == (("CHRISTMAS SNOWBALLS", "Christmas Snowballs"),)
    assert counts[NameRule.HYPHENS].packs == 0
    # The same examples every time: a page redrawn does not shuffle them.
    assert rule_counts(packs, load_default()) == rule_counts(list(reversed(packs)), load_default())


def test_a_librarys_packs_are_read_without_the_ones_gone_from_the_share(tmp_path):
    config = _config(tmp_path)
    _pack(tmp_path / "Models", "Gambrel", "Isaac_Curtis")
    _pack(tmp_path / "Models", "Gambrel", "Hollow Kettle")
    _pack(tmp_path / "stl_lib", "Cat", "Elf")
    reconcile_library(config)
    conn = _conn(config)
    try:
        gone = conn.execute("SELECT id FROM packs WHERE display_name = 'Hollow Kettle'").fetchone()["id"]
        library_db.record_missing_packs(conn, [gone], [])
        models = conn.execute("SELECT folder_id FROM packs WHERE display_name = 'Isaac_Curtis'").fetchone()[0]

        packs = pack_renames.pack_folders(conn, models)
    finally:
        conn.close()

    assert [(pack.category, pack.name) for pack in packs] == [("Gambrel", "Isaac_Curtis")]
    assert packs[0].path == str(tmp_path / "Models" / "Gambrel" / "Isaac_Curtis")


# --- a library's switches, its list, and what is remembered ---


def _library_folder(name_rules: str | None) -> LibraryFolder:
    return LibraryFolder(
        id=2, path=Path(ROOT), label="Models", origin="page", read_only=False, unavailable_since=None,
        set_aside_at=None, added_at="", name_rules=name_rules,
    )


def test_a_librarys_switches_are_the_defaults_until_one_is_stored():
    assert pack_renames.rules_of(_library_folder(None)) == DEFAULT_RULES
    assert pack_renames.rules_of(_library_folder("[]")) == frozenset()
    assert pack_renames.rules_of(_library_folder('["hyphens", "spaces"]')) == {NameRule.HYPHENS, NameRule.SPACES}


def test_a_stored_switch_that_is_no_switch_is_passed_over(caplog):
    assert pack_renames.rules_of(_library_folder('["spaces", "retired_rule"]')) == {NameRule.SPACES}
    assert "retired_rule" in caplog.text


def test_the_list_is_by_category_then_name_without_case_the_kept_in_their_places():
    packs = _packs(
        ("gambrel", "Zelda_Link"),
        ("Gambrel", "Hollow Kettle (2)"),
        ("Gambrel", "Hollow Kettle"),
        ("Gambrel", "agate_Queen"),
        ("Adult", "Lady_Derby"),
        ("Gambrel", "Isaac_Curtis"),
    )
    names = pack_renames.LibraryNames(
        rules=DEFAULT_RULES, counts=(), renames=work_out(packs, load_default(), DEFAULT_RULES)
    )

    listing = pack_renames.names_list(names)

    assert (listing.renamed, listing.taken, listing.unusable, listing.kept) == (4, 1, 0, 0)
    # A pack keeping its name stays in its place, saying why.
    assert [(category, [row.old_name for row in rows]) for category, rows in listing.by_category] == [
        ("Adult", ["Lady_Derby"]),
        ("Gambrel", ["agate_Queen", "Hollow Kettle (2)", "Isaac_Curtis"]),
        ("gambrel", ["Zelda_Link"]),
    ]
    [lady] = listing.by_category[0][1]
    assert (lady.pack_id, lady.value, lady.rules, lady.state) == (5, "Lady Derby", (NameRule.UNDERSCORES,), "renamed")
    assert lady.old == (("Lady", False), ("_", True), ("Derby", False))
    kept = listing.row(2)
    assert (kept.old_name, kept.value, kept.state, kept.holders) == (
        "Hollow Kettle (2)", "Hollow Kettle", "taken", ((3, "Hollow Kettle"),)
    )
    assert listing.rules == tuple(NameRule)


def test_a_rename_marks_what_it_takes_out_and_what_it_puts_in():
    assert pack_renames.marked_change("Isaac_Curtis", "Isaac Curtis") == (
        (("Isaac", False), ("_", True), ("Curtis", False)),
        (("Isaac", False), (" ", True), ("Curtis", False)),
    )
    # A removal only takes out; capitals lowered are changes too.
    assert pack_renames.marked_change("Mercenary Yeti @Shareanvils", "Mercenary Yeti") == (
        (("Mercenary Yeti", False), (" @Shareanvils", True)),
        (("Mercenary Yeti", False),),
    )
    old, new = pack_renames.marked_change("TARGARYEN", "Targaryen")
    assert "".join(t for t, changed in old if changed) == "ARGARYEN"
    assert "".join(t for t, changed in new if changed) == "argaryen"


def test_a_librarys_renames_are_remembered_until_its_packs_change(tmp_path):
    config = _config(tmp_path)
    _pack(tmp_path / "Models", "Gambrel", "Isaac_Curtis")
    reconcile_library(config)
    gambrel = tmp_path / "Models" / "Gambrel"
    conn = _conn(config)
    try:
        pack = conn.execute("SELECT id, folder_id FROM packs WHERE display_name = 'Isaac_Curtis'").fetchone()
        library = library_folders.folder(conn, pack["folder_id"])
        first = pack_renames.library_names(conn, library, load_default())
        again = pack_renames.library_names(conn, library, load_default())
        # Renamed by hand on its page.
        (gambrel / "Isaac_Curtis").rename(gambrel / "Isaac Curtis")
        library_db.set_pack_name(conn, pack["id"], "Isaac Curtis", str(gambrel / "Isaac Curtis"))
        changed = pack_renames.library_names(conn, library, load_default())
    finally:
        conn.close()

    assert again.renames is first.renames and again.counts is first.counts
    assert [r.old_name for r in first.renames.renames] == ["Isaac_Curtis"]
    assert changed.renames.renames == ()


def test_a_pack_filed_under_a_name_typed_in_the_pre_check_is_not_renamed(tmp_path, monkeypatch):
    """The pre-check's Pack name box is a name a person typed, as a rename
    on the pack's page is: the run records it as chosen, and the rules
    leave it alone. A download named by the rules is recorded with none."""
    import zipfile
    from collections import namedtuple

    from omnichest3d.config import Config
    from omnichest3d.execution.runner import run_batch
    from omnichest3d.planning import freespace, name_overrides
    from omnichest3d.planning.dryrun import run_dry_run

    usage = namedtuple("usage", ["total", "used", "free"])
    monkeypatch.setattr(freespace.shutil, "disk_usage", lambda _p: usage(1024**4, 0, 1024**4))
    for name in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / name).mkdir()
    config = Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
        render_after_run=False,
    )
    for archive, model in (("dragon.zip", b"solid dragon"), ("goblin horde.zip", b"solid goblin")):
        with zipfile.ZipFile(config.stl_dl_path / archive, "w") as zf:
            zf.writestr("model.stl", model)
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        dragon = next(up.unit for up in run_dry_run(config).unit_plans if up.unit.display_name == "dragon")
        name_overrides.set_name(
            config.config_path, unit_id=dragon.unit_id, name="DRAGON_KING v2", source_name="dragon.zip"
        )

        assert run_batch(config).summary.extracted_count == 2

        chosen = dict(conn.execute("SELECT display_name, chosen_name FROM packs"))
        assert chosen == {"DRAGON_KING v2": "DRAGON_KING v2", "goblin horde": None}
        worked = work_out(pack_renames.pack_folders(conn, 1), load_default(), DEFAULT_RULES)
        assert not worked.renames
        assert [held.old_name for held in worked.held] == ["DRAGON_KING v2"]
    finally:
        conn.close()
