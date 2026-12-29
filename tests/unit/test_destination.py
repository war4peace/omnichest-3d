from pathlib import Path

import pytest

from omnichest3d.discovery.models import IntakeKind, IntakeUnit, SourceFile
from omnichest3d.execution.covers import normalised_for_match
from omnichest3d.naming.marketing_strings import MarketingStringDB, MarketingStringEntry
from omnichest3d.naming.sanitize import pack_key
from omnichest3d.planning.destination import resolve_destination


def _unit(display_name: str) -> IntakeUnit:
    sf = SourceFile(name=f"{display_name}.zip", path=Path("/x"), size_bytes=10, ext="zip")
    return IntakeUnit(kind=IntakeKind.SINGLE_ARCHIVE, display_name=display_name, sources=(sf,))


def test_filler_chars_normalized():
    db = MarketingStringDB(version=1, entries=())
    plan, notes = resolve_destination(_unit("Jumping+Weasel"), Path("/stl_out"), db)
    assert plan.stl_tmp_folder_name == "Jumping Weasel"
    assert notes == []


def test_marketing_string_stripped_and_noted():
    db = MarketingStringDB(
        version=3,
        entries=(MarketingStringEntry(pattern="@samplestl", match="substring", case_sensitive=False),),
    )
    plan, notes = resolve_destination(_unit("Diorama @samplestl"), Path("/stl_out"), db)
    assert "@samplestl" not in plan.stl_tmp_folder_name
    assert plan.stl_tmp_folder_name == "Diorama"
    assert len(notes) == 1
    assert notes[0] == "Removed from the name: “@samplestl”."


def test_generated_timestamp_stripped_and_noted():
    db = MarketingStringDB(version=1, entries=())
    plan, notes = resolve_destination(
        _unit("USS_Endeavours_NCC_1701_A_3D_Printing_Model_Assembly_20250105T221125Z"),
        Path("/stl_out"),
        db,
    )
    assert plan.stl_tmp_folder_name == "USS Endeavours NCC 1701 A 3D Printing Model Assembly"
    assert len(notes) == 1
    assert "20250105T221125Z" in notes[0]


def test_marketing_string_and_timestamp_both_stripped_together():
    db = MarketingStringDB(
        version=1,
        entries=(MarketingStringEntry(pattern="@samplestl", match="substring", case_sensitive=False),),
    )
    plan, notes = resolve_destination(
        _unit("Diorama @samplestl_20250105T221125Z"), Path("/stl_out"), db
    )
    assert plan.stl_tmp_folder_name == "Diorama"
    assert notes == ["Removed from the name: “@samplestl”, “20250105T221125Z”."]


def test_emoji_stripped_and_noted():
    db = MarketingStringDB(version=1, entries=())
    plan, notes = resolve_destination(
        _unit("1949 Reed F-1 William La Sage 👊"), Path("/stl_out"), db
    )
    assert plan.stl_tmp_folder_name == "1949 Reed F 1 William La Sage"
    assert len(notes) == 1
    assert "👊" in notes[0]


def test_hyphen_treated_as_word_separator():
    db = MarketingStringDB(version=1, entries=())
    plan, _notes = resolve_destination(
        _unit("rally-speedsters-kit-card-model_files"), Path("/stl_out"), db
    )
    assert plan.stl_tmp_folder_name == "rally speedsters kit card model files"


def test_trailing_stl_suffix_stripped_and_noted():
    db = MarketingStringDB(version=1, entries=())
    plan, notes = resolve_destination(_unit("portapenne_stls"), Path("/stl_out"), db)
    assert plan.stl_tmp_folder_name == "portapenne"
    assert len(notes) == 1
    assert "stls" in notes[0]


def test_rigborn_zip_variant_name_deduplicated_and_extension_stripped():
    db = MarketingStringDB(version=1, entries=())
    plan, notes = resolve_destination(
        _unit("1-6 Scale Rigborn Ca.zip - 1-6 Scale Rigborn Ca"), Path("/stl_out"), db
    )
    # A hyphen between two digits stays (the hyphen switch).
    assert plan.stl_tmp_folder_name == "1-6 Scale Rigborn Ca"
    assert any("“.zip”" in n for n in notes), notes
    assert any("“1-6 Scale Rigborn Ca”" in n for n in notes), notes


def test_rigborn_rar_variant_name_deduplicated_keeps_pre_supported():
    db = MarketingStringDB(version=1, entries=())
    plan, notes = resolve_destination(
        _unit("1_6_Scale_Rigborn_Cu3D_Pre_Supported_rar_1_6_Scale_Rigborn_Cu3D"),
        Path("/stl_out"),
        db,
    )
    assert plan.stl_tmp_folder_name == "1-6 Scale Rigborn Cu3D Pre Supported"


def test_trailing_windows_duplicate_suffix_stripped_and_noted():
    db = MarketingStringDB(version=1, entries=())
    plan, notes = resolve_destination(_unit("Complete+Tea+Set (1)"), Path("/stl_out"), db)
    assert plan.stl_tmp_folder_name == "Complete Tea Set"
    assert len(notes) == 1
    assert "(1)" in notes[0]


def test_hehestl_nom_img_variant_stripped_via_marketing_db():
    db = MarketingStringDB(
        version=1,
        entries=(MarketingStringEntry(pattern=" nom img@hehestl", match="substring", case_sensitive=False),),
    )
    plan, _notes = resolve_destination(
        _unit("Alex Luis Armstrong nom img@hehestl"), Path("/stl_out"), db
    )
    assert plan.stl_tmp_folder_name == "Alex Luis Armstrong"


def test_stl_out_path_resolves_under_unsorted():
    db = MarketingStringDB(version=1, entries=())
    plan, _notes = resolve_destination(_unit("Foo"), Path("/stl_out"), db)
    assert plan.stl_out_path == Path("/stl_out/_UNSORTED/Foo")


# Every input below was produced by running the real strip chain against
# the real marketing-strings db (v3) and the real configured roots; each
# one resolved to the share root itself, or - for "_.._"
# - to /mnt/nas, the directory holding all three shares.
@pytest.mark.parametrize(
    "raw",
    [
        "@Paper_3D_STL",  # a real creator handle, quoted in marketing_strings.py
        "20250105T221125Z",  # a generated timestamp and nothing else
        "7z",  # an embedded archive-format word and nothing else
        "___",  # filler chars only
        "\U0001F409",  # emoji only
        "zip",  # an embedded archive-format word and nothing else
        "rar",
        # Filler chars around a dot reduced to ".", the root itself, and
        # "..", its PARENT, until the chain's last step took a trailing
        # dot off too: now they reduce to nothing.
        "_._",
        "-.-",
        "+.+",
        "_.._",
    ],
)
def test_a_name_that_sanitizes_to_nothing_falls_back_to_the_raw_name(raw):
    db = MarketingStringDB(
        version=3,
        entries=(MarketingStringEntry(pattern="@Paper_3D_STL", match="substring", case_sensitive=False),),
    )
    plan, notes = resolve_destination(_unit(raw), Path("/stl_out"), db)

    assert plan.stl_tmp_folder_name == raw
    assert plan.stl_out_path == Path("/stl_out/_UNSORTED") / raw
    assert notes == [f"The naming rules left no usable name, so the pack keeps the download's name, “{raw}”."]


@pytest.mark.parametrize("raw", ["@Paper_3D_STL", "___", "_.._", "\U0001F409"])
def test_a_degenerate_name_never_resolves_to_a_share_root_or_its_parent(raw):
    """The point of the guard: `root / ""` is `root`, and `root / ".."` is
    the directory holding every share. Both paths must land strictly
    inside their own root."""
    db = MarketingStringDB(
        version=3,
        entries=(MarketingStringEntry(pattern="@Paper_3D_STL", match="substring", case_sensitive=False),),
    )
    stl_out = Path("/mnt/nas/stl_lib")
    plan, _notes = resolve_destination(_unit(raw), stl_out, db)

    resolved = plan.stl_out_path.resolve()
    assert resolved != stl_out.resolve()
    assert resolved.is_relative_to(stl_out.resolve())


def test_a_blank_raw_name_falls_back_to_the_synthetic_unit_id():
    db = MarketingStringDB(version=1, entries=())
    unit = _unit("   ")
    plan, notes = resolve_destination(unit, Path("/stl_out"), db)

    assert plan.stl_tmp_folder_name == f"unnamed-{unit.unit_id[:8]}"
    assert any("nor the download's own name gave a usable name" in n for n in notes), notes


def test_an_ordinary_name_gets_no_fallback_note():
    db = MarketingStringDB(version=1, entries=())
    plan, notes = resolve_destination(_unit("Jumping+Weasel"), Path("/stl_out"), db)
    assert plan.stl_tmp_folder_name == "Jumping Weasel"
    assert not any("name reduced to" in n for n in notes), notes


def test_the_folder_name_and_the_match_key_are_the_same_chain():
    """The defect this guards is not a wrong answer, it is two answers.
    resolve_destination names the folder, covers.normalised_for_match
    decides whether an image is named after that folder, and
    discovery/scanner.py decides whether an image beside an archive
    belongs to it - three readings of one name, which were three copies
    of one ordering until they were moved onto naming.pack_key. If they
    ever drift, a pack's own cover stops matching its own folder and
    nothing fails loudly."""
    db = MarketingStringDB(
        version=3, entries=(MarketingStringEntry(pattern="@samplestl", match="at_prefix_token"),)
    )
    name = "Warden_Jameson @samplestl_stls 👊 (1)"

    plan, _notes = resolve_destination(_unit(name), Path("/stl_out"), db)

    assert normalised_for_match(name, db) == plan.stl_tmp_folder_name.lower()
    assert pack_key(name, db).name == plan.stl_tmp_folder_name


def test_an_upload_id_never_reaches_the_folder_name():
    """A download site's code must not reach a folder's name, as in
    `Magnetic T Rex 4424a8d683`."""
    db = MarketingStringDB(version=1, entries=())
    plan, notes = resolve_destination(
        _unit("Magnetic_T_Rex_4424a8d683"), Path("/stl_out"), db
    )

    assert plan.stl_tmp_folder_name == "Magnetic T Rex"
    assert plan.stl_out_path == Path("/stl_out/_UNSORTED/Magnetic T Rex")
    assert any("“4424a8d683”" in n for n in notes)


# --- a name the operator typed into the pre-check (planning/name_overrides.py) ---


def test_a_hand_set_name_replaces_the_whole_chain():
    db = MarketingStringDB(
        version=3,
        entries=(MarketingStringEntry(pattern="@samplestl", match="substring", case_sensitive=False),),
    )
    plan, notes = resolve_destination(
        _unit("Heron+bambu+7+colors+v2 @samplestl"),
        Path("/stl_out"),
        db,
        override="Heron Bambu 7 colors version 2",
    )
    assert plan.stl_tmp_folder_name == "Heron Bambu 7 colors version 2"
    assert plan.stl_out_path == Path("/stl_out/_UNSORTED/Heron Bambu 7 colors version 2")
    assert plan.hand_set is True
    # The chain's own notes describe a name nobody is using any more.
    assert len(notes) == 1
    assert notes[0].startswith("You typed this name.")
    assert "Heron bambu 7 colors v2" in notes[0]


def test_a_hand_set_name_is_marked_as_one_even_when_it_matches_the_automatic_one():
    db = MarketingStringDB(version=1, entries=())
    plan, notes = resolve_destination(
        _unit("Jumping+Weasel"), Path("/stl_out"), db, override="Jumping Weasel"
    )
    assert plan.stl_tmp_folder_name == "Jumping Weasel"
    assert plan.hand_set is True
    # Nothing to say: the name is what the chain produced anyway.
    assert notes == []


def test_no_override_leaves_the_plan_exactly_as_it_was():
    db = MarketingStringDB(version=1, entries=())
    for override in (None, "", "   "):
        plan, notes = resolve_destination(
            _unit("Jumping+Weasel"), Path("/stl_out"), db, override=override
        )
        assert plan.stl_tmp_folder_name == "Jumping Weasel"
        assert plan.hand_set is False


@pytest.mark.parametrize("degenerate", [".", "..", " . "])
def test_a_degenerate_override_is_ignored_rather_than_joined_onto_a_path(degenerate):
    # name_overrides.clean refuses these long before here; this is the
    # guard that keeps "the folder name is never degenerate" true of
    # resolve_destination itself, whatever reaches it.
    db = MarketingStringDB(version=1, entries=())
    plan, _ = resolve_destination(
        _unit("Jumping+Weasel"), Path("/stl_out"), db, override=degenerate
    )
    assert plan.stl_tmp_folder_name == "Jumping Weasel"
    assert plan.hand_set is False


# --- a category chosen in the pre-check (planning/pack_categories.py) ---


def _empty_db():
    return MarketingStringDB(version=1, entries=[])


def test_a_chosen_category_files_the_pack_there():
    plan, _notes = resolve_destination(
        _unit("Dragon"), Path("/out"), _empty_db(), category="Fantasy"
    )

    assert plan.stl_out_path == Path("/out/Fantasy/Dragon")
    assert plan.category == "Fantasy"


def test_no_category_is_unsorted_as_it_always_was():
    plan, _notes = resolve_destination(_unit("Dragon"), Path("/out"), _empty_db())

    assert plan.stl_out_path == Path("/out/_UNSORTED/Dragon")
    assert plan.category == "_UNSORTED"


def test_a_category_only_moves_the_stl_out_half():
    """The run's folder in stl_tmp is flat and has no categories: the
    extraction folder is the same wherever the pack is headed."""
    filed, _ = resolve_destination(
        _unit("Dragon"), Path("/out"), _empty_db(), category="Animals"
    )
    unfiled, _ = resolve_destination(_unit("Dragon"), Path("/out"), _empty_db())

    assert filed.stl_tmp_folder_name == unfiled.stl_tmp_folder_name == "Dragon"
    assert filed.stl_out_path != unfiled.stl_out_path


@pytest.mark.parametrize("degenerate", ["", "   ", ".", ".."])
def test_a_degenerate_category_can_never_make_the_share_root_the_category(degenerate):
    """The same invariant the folder NAME has: `..` would put the pack in
    the share's parent. pack_categories validates on the way in and out;
    this holds even if something unvalidated reached it."""
    plan, _ = resolve_destination(
        _unit("Dragon"), Path("/out"), _empty_db(), category=degenerate
    )
    assert plan.stl_out_path == Path("/out/_UNSORTED/Dragon")


@pytest.mark.parametrize(
    ("download", "folder", "note"),
    [
        ("Who? Me", "Who_ Me", "Changed for Windows: “?” became “_”."),
        ("Scale 1:6 Bust", "Scale 1-6 Bust", "Changed for Windows: “:” became “-”."),
        ("A<B> Dragon", "A_B_ Dragon", "Changed for Windows: “<” became “_”, “>” became “_”."),
        ("Pipe | Wrench", "Pipe _ Wrench", "Changed for Windows: “|” became “_”."),
        ('Star "Wars" Trooper', "Star _Wars_ Trooper", "Changed for Windows: “\"” became “_”."),
        ("CON", "Con_", "Windows keeps the name “Con” for a device, so “Con” became “Con_”."),
        ("Aux", "Aux_", "Windows keeps the name “Aux” for a device, so “Aux” became “Aux_”."),
        ("COM1", "COM1_", "Windows keeps the name “COM1” for a device, so “COM1” became “COM1_”."),
    ],
)
def test_a_download_name_windows_cannot_open_is_repaired_as_the_typed_name_rule_would(download, folder, note):
    """What Windows cannot hold, as in `_UNSORTED/Who? Me` - a folder
    Explorer shows under an 8.3 name and the helper refuses - is
    replaced, the row says how, and the name is one a user could type."""
    from omnichest3d.execution.library_moves import refuse_bad_component

    db = MarketingStringDB(version=1, entries=())
    plan, notes = resolve_destination(_unit(download), Path("/stl_out"), db)

    assert plan.stl_tmp_folder_name == folder and plan.stl_out_path.name == folder
    assert note in notes
    assert refuse_bad_component(folder, what="pack name") == folder


def test_a_name_the_chain_leaves_nothing_of_falls_back_to_one_windows_can_hold():
    db = MarketingStringDB(
        version=1, entries=(MarketingStringEntry(pattern="Who? Me", match="substring", case_sensitive=False),)
    )
    plan, _notes = resolve_destination(_unit("Who? Me"), Path("/stl_out"), db)
    assert plan.stl_tmp_folder_name == "Who_ Me"
