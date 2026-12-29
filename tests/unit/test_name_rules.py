"""The naming rules switched on and off one at a time.

The rules that name a download, offered for an imported library's packs,
each with a switch of its own. Several only ever worked because rule 2
ran before them and made every separator a space, so each is tested here
with the others off - and a download, which gets every rule, is tested
against the names the chain gave before any of this existed.
"""

from __future__ import annotations

import pytest

from omnichest3d.naming.marketing_strings import load_default
from omnichest3d.naming.sanitize import EVERY_RULE, NameRule, pack_key


def _alone(name: str, rule: NameRule) -> str:
    return pack_key(name, load_default(), rules={rule}, keep_leading_underscore=True).name


def _library(name: str, rules=EVERY_RULE) -> str:
    return pack_key(name, load_default(), rules=rules, keep_leading_underscore=True).name


# --- each switch on its own, on names of real shapes ---


@pytest.mark.parametrize(
    ("rule", "name", "renamed"),
    [
        (NameRule.CREATOR_TAGS, "Mercenary Yeti @Shareanvils", "Mercenary Yeti"),
        (NameRule.TIMESTAMPS, "EmbeRat_LumoFFX_V2-20210802T110802Z-001", "EmbeRat_LumoFFX_V2"),
        (NameRule.EMOJI, "Meteor ♥ Heart Halley", "Meteor Heart Halley"),
        (NameRule.UNDERSCORES, "Sumerian+Temple", "Sumerian Temple"),
        (NameRule.HYPHENS, "Sea-grub-destroyer-by-Mordike_Supported", "Sea grub destroyer by Mordike_Supported"),
        (NameRule.SPACES, "Ida wang  included Adult content", "Ida wang included Adult content"),
        (
            NameRule.ARCHIVE_WORDS,
            "DuskPool_MicroPliNth_Series.zip (Unzipped Files)",
            "DuskPool_MicroPliNth_Series (Unzipped Files)",
        ),
        (NameRule.TITLE_TWICE, "Mortal Karnat - Roiden Mortal Karnat", "Mortal Karnat - Roiden"),
        (NameRule.STL_SUFFIX, "Octopus_Basket_STLs", "Octopus_Basket"),
        (NameRule.COPY_NUMBER, "Blackthorne Assassins (2)", "Blackthorne Assassins"),
        (NameRule.UPLOAD_ID, "Soft_Panda_Bear_8053859190", "Soft_Panda_Bear"),
        (NameRule.SHOUTED, "CHRISTMAS SNOWBALLS", "Christmas Snowballs"),
    ],
)
def test_each_switch_on_its_own(rule, name, renamed):
    result = pack_key(name, load_default(), rules={rule}, keep_leading_underscore=True)
    assert result.name == renamed
    assert result.rules == (rule,)


def test_the_switches_are_named_as_they_are_stored_and_a_wrong_one_is_refused():
    """A library's switches come back out of the database as strings, and
    a misspelt one silently doing nothing would be found out by nobody."""
    assert pack_key("Sumerian+Temple", load_default(), rules={"underscores"}).name == "Sumerian Temple"
    with pytest.raises(ValueError):
        pack_key("Sumerian+Temple", load_default(), rules={"underscore"})


def test_the_rules_that_changed_a_name_are_reported_in_the_chains_order():
    result = pack_key("GHOST_RAVEN_BOC_JUNE_2023-20230619T082824Z-001", load_default())
    assert result.name == "Ghost Raven Boc June 2023"
    assert result.rules == (NameRule.TIMESTAMPS, NameRule.UNDERSCORES, NameRule.SHOUTED)


# --- a removal leaves one separator ---


def test_a_removal_at_the_end_takes_its_separator_with_it():
    """With the underscores kept, a creator tag used to leave the `_`
    before it: 48 of one library's 87 names the removals change would
    have kept a doubled or trailing separator."""
    assert _alone("Copper_Bells_Guards_of_the_undercity_Deep_Gnomes_@tridrob", NameRule.CREATOR_TAGS) == (
        "Copper_Bells_Guards_of_the_undercity_Deep_Gnomes"
    )
    assert _alone("vintage pistol-20181027T041651Z-001", NameRule.TIMESTAMPS) == "vintage pistol"


def test_a_removal_inside_a_name_leaves_one_separator_a_space_first():
    assert _alone("Foo_20230619T082824Z_Bar", NameRule.TIMESTAMPS) == "Foo_Bar"
    assert _alone("Foo_20230619T082824Z Bar", NameRule.TIMESTAMPS) == "Foo Bar"
    # A creator tag runs to the end of its word, underscores included.
    assert _alone("Mortal Karnat - Lio Kang_@stl_nook", NameRule.CREATOR_TAGS) == "Mortal Karnat - Lio Kang"
    assert _alone("Meteor ♥ Heart Halley", NameRule.EMOJI) == "Meteor Heart Halley"
    assert _alone("Henry_Porter_.zip (Unzipped Files)", NameRule.ARCHIVE_WORDS) == "Henry_Porter (Unzipped Files)"


def test_a_removal_with_no_separator_around_it_leaves_what_it_always_did():
    """Nothing for an emoji or a tag, a space for rule 10 - what a download
    has always been given, which the fixture test holds the chain to."""
    assert _alone("Meteor♥Heart", NameRule.EMOJI) == "MeteorHeart"
    assert _alone("Ca.zip(Unzipped", NameRule.ARCHIVE_WORDS) == "Ca (Unzipped"


# --- the rules that only worked after rule 2 ---


def test_the_trailing_rules_take_whatever_separator_stands_before_them():
    assert _alone("Octopus_Basket_STLs", NameRule.STL_SUFFIX) == "Octopus_Basket"
    assert _alone("owl paladin -pose_3(1)", NameRule.COPY_NUMBER) == "owl paladin -pose_3"
    assert _alone("Animal - Defender_of_the_Meadow_4f7b9c97be", NameRule.UPLOAD_ID) == (
        "Animal - Defender_of_the_Meadow"
    )


def test_the_trailing_rules_report_the_suffix_not_its_separator():
    """The notes are what the pre-check prints."""
    db = load_default()
    assert pack_key("Octopus_Basket_STLs", db, rules={NameRule.STL_SUFFIX}).notes == (
        "Removed from the name: “STLs”.",
    )
    assert pack_key("Soft_Panda_Bear_8053859190", db, rules={NameRule.UPLOAD_ID}).notes == (
        "Removed from the name: “8053859190”.",
    )


def test_rule_10_reads_an_underscore_as_the_end_of_a_word():
    assert _alone("Recruits_Bundle_ZIP", NameRule.ARCHIVE_WORDS) == "Recruits_Bundle"
    assert _alone("Sons_of_Fenrir_Auto_Rifle_Squad_7z", NameRule.ARCHIVE_WORDS) == "Sons_of_Fenrir_Auto_Rifle_Squad"
    # ...and still finds no word inside a word.
    assert _alone("Zippy_the_Clown", NameRule.ARCHIVE_WORDS) == "Zippy_the_Clown"
    assert _alone("Suicide_Squad (Unzipped Files)", NameRule.ARCHIVE_WORDS) == "Suicide_Squad (Unzipped Files)"


def test_rule_10_takes_a_first_volumes_part1_off_the_end():
    """A split RAR's volumes are unpacked into one folder named after
    the first, `pack.part1` - "only folder names with the exact ".part1"
    or ".PART1" suffix"."""
    assert _alone("Ruins of Thunder.part1", NameRule.ARCHIVE_WORDS) == "Ruins of Thunder"
    assert _alone("HERETECH.PART1", NameRule.ARCHIVE_WORDS) == "HERETECH"
    # The first of a set of 10 or more: "yes, include .part01 too".
    assert _alone("Sea Goats Tide Army.part01", NameRule.ARCHIVE_WORDS) == "Sea Goats Tide Army"
    assert _alone("Beastmen.PART01", NameRule.ARCHIVE_WORDS) == "Beastmen"
    # A format word it stood after goes too, and leaves no space behind.
    assert _alone("WARDEN - Dr Stronge Sculpture (Non Supported)_zip.part1", NameRule.ARCHIVE_WORDS) == (
        "WARDEN - Dr Stronge Sculpture (Non Supported)"
    )
    assert _library("WARDEN - Dr Stronge Sculpture (Non Supported)_zip.part1") == (
        "WARDEN - Dr Stronge Sculpture (Non Supported)"
    )
    # A creator tag after it is gone first: rule 3 runs before.
    tagged = pack_key(
        "City of Tabor KS - Black Shelves Games.part1_@stl_nook",
        load_default(),
        rules={NameRule.CREATOR_TAGS, NameRule.ARCHIVE_WORDS},
    )
    assert tagged.name == "City of Tabor KS - Black Shelves Games"
    assert pack_key("Ruins of Thunder.part1", load_default(), rules={NameRule.ARCHIVE_WORDS}).notes == (
        "Removed from the name: “.part1”.",
    )


def test_rule_10_leaves_every_other_part_as_it_is():
    for name in (
        "Hexengarde - PlutonSTL.part2",
        "Pack.part02",
        "Pack.part10",
        "Pack.part001",
        "Haunted Manor Part 1",
        "Bandits_and_Heroes_of_the_Flooded_City_Unsupported_part1",
        "rED-INk -2021 july part1",
        "Ruins.part1 Extra",
    ):
        assert _alone(name, NameRule.ARCHIVE_WORDS) == name, name
    # Off, it stays.
    assert _alone("Ruins of Thunder.part1", NameRule.SPACES) == "Ruins of Thunder.part1"


def test_the_hyphen_switch_turns_only_a_hyphen_joining_two_words_into_a_space():
    """`Sea-grub-destroyer -by-Mordike_Supported` loses its hyphens, `Sorix
    - Alice (Resident Eden)` stays as it is; and a hyphen between two
    digits stays. A word such as `Spider-Man` is a space too."""
    for name, renamed in (
        ("Sea-grub-destroyer-by-Mordike", "Sea grub destroyer by Mordike"),
        ("tissue-box-cover-1-curved-brick-pattern-model files", "tissue box cover 1 curved brick pattern model files"),
        ("Spider-Man_HomeComing_Version", "Spider Man_HomeComing_Version"),
        ("T-34-85", "T 34-85"),
        ("FORGE-2023-02-Scarlet", "FORGE 2023-02 Scarlet"),
        ("Pack--name", "Pack name"),
        # A hyphen at either end joins nothing.
        ("Grout Adult-", "Grout Adult"),
        ("Kong -", "Kong"),
        ("-Lead", "Lead"),
    ):
        assert _alone(name, NameRule.HYPHENS) == renamed, name
    for name in (
        "Sorix - Alice (Resident Eden)",
        "BS - 2023-05 - Battle Sisters",
        "Trooper III MKV (1-72)",
        "Ironman Mark 46-47",
        # A hyphen spaced on one side is a separator, typed as it was.
        "Tidal Forge- February 2022",
        "Archangel -3DArtPals",
        # Beside a separator whose switch is off, it is no joining hyphen.
        "Ronma_and_Pochan_-_X",
    ):
        assert _alone(name, NameRule.HYPHENS) == name, name
    # With the underscores, a typed " - " between them stays.
    assert _library("Ronma_and_Pochan_-_DiKarooo3D") == "Ronma and Pochan - DiKarooo3D"
    assert _library("Sea-grub-destroyer-by-Mordike_Supported") == "Sea grub destroyer by Mordike Supported"


def test_an_underscore_between_two_digits_becomes_a_hyphen():
    """`1_10` stands for a scale, 1/10 or 1:10, which no folder's name can
    hold; the closest is 1-10."""
    for name, renamed in (
        ("Game of Tyrants - Jan Snow 1_10", "Game of Tyrants - Jan Snow 1-10"),
        ("Rigborn 1_6 Scale", "Rigborn 1-6 Scale"),
        ("1_200 Boats and aircraft Pack 2", "1-200 Boats and aircraft Pack 2"),
        ("Archbuilder_Games_2022_07_Speak", "Archbuilder Games 2022-07 Speak"),
        ("SBoD Slayer 13_5_2023", "SBoD Slayer 13-5-2023"),
        ("Set 1__10", "Set 1-10"),
        # Beside a letter, a space or a plus sign, it is a space as ever.
        ("Cyberpunk_2088_v2_final", "Cyberpunk 2088 v2 final"),
        ("Vase 1 _10", "Vase 1 10"),
        ("Vase 1+10", "Vase 1 10"),
        ("Vase 1_+10", "Vase 1 10"),
    ):
        assert _alone(name, NameRule.UNDERSCORES) == renamed, name
        # The hyphen switch keeps it, and the rules find nothing more to do.
        assert _library(name) == renamed and _library(renamed) == renamed, name
    # The switch off, the underscore stays.
    assert _alone("Rigborn 1_6 Scale", NameRule.HYPHENS) == "Rigborn 1_6 Scale"
    # A download id after a number still goes.
    assert _library("Robot_2_8053859190") == "Robot 2"
    # What was matched before still is.
    db = load_default()
    assert len({pack_key(name, db).key for name in ("Jan Snow 1_10", "Jan Snow 1 10", "Jan Snow 1-10")}) == 1


def test_a_key_is_the_same_whatever_the_hyphens_kept():
    """Downloads keep a spaced ` - `. A key is only a join key - a sidecar
    to its archive, an image to its folder - and the names it joins were
    often named apart: it is the key every hyphen a space made, so what
    matched still does."""
    db = load_default()
    names = ("Bird+Cage+-+Bowl+Feeder", "Bird Cage Bowl Feeder", "Bird-Cage - Bowl-Feeder")
    keys = {pack_key(name, db).key for name in names}
    assert keys == {"bird cage bowl feeder"}
    assert pack_key("Bird+Cage+-+Bowl+Feeder", db).name == "Bird Cage - Bowl Feeder"
    assert pack_key("BS - 2023-05 - Battle Sisters", db).key == "bs 2023 05 battle sisters"


def test_rule_13_takes_a_temporary_files_date_number_and_random_part_off_the_end():
    """[name][yyyymmdd]-[digits]-[random characters] is Ruby's name for a
    temporary file, under which a download site zips a download."""
    for name, renamed in (
        ("lantern-love20230328-68276-ut4asm", "lantern-love"),
        ("kx-1-airplane20220315-8739-13ke1t7", "kx-1-airplane"),
        ("skyline_tin_captain_perch_joystick_holder20201111_26901_j9qjyh", "skyline_tin_captain_perch_joystick_holder"),
        # A separator before the date goes with it; a digit stays.
        ("bulwark_guts_on_edge_character_20230214_62_lixwr8", "bulwark_guts_on_edge_character"),
        ("smartphone-support-x7k220200711-22628-pcm74r", "smartphone-support-x7k2"),
        ("Vase - test-tube-vase-tinkererbox-220230612-117717-x5a3l1", "Vase - test-tube-vase-tinkererbox-2"),
        # A download's, its separators spaces, its process number 1.
        ("scx40 ronin pickup truck20260914 1 uxmm41", "scx40 ronin pickup truck"),
        ("lunar-base-scaled-one-in-two-million20210414-7399-jzirp", "lunar-base-scaled-one-in-two-million"),
    ):
        assert _alone(name, NameRule.UPLOAD_ID) == renamed, name
    for name in (
        "Model 20231399-5-abcdef",  # no such date
        "abc20230101-5-v2",  # too short to be the random part
        "x20230101-5-abcdefgh",  # too long
        "lantern-love20230328-68276-ut4asm extra",  # not at the end
        "Event 20230101",
        "20230328-68276-ut4asm",  # nothing would be left
    ):
        assert _alone(name, NameRule.UPLOAD_ID) == name, name
    # The copy number goes first, and the rest of the rules after.
    assert _library("vega-vs-chan-lu-statue20210816-6851-1by5ecs (1)") == "vega vs chan lu statue"
    assert pack_key("lantern-love20230328-68276-ut4asm", load_default(), rules={NameRule.UPLOAD_ID}).notes == (
        "Removed from the name: “20230328-68276-ut4asm”.",
    )


def test_one_pass_of_the_rules_gives_the_final_name():
    """What one rule takes off the end bared what an earlier one looks
    for, and the rules, run again, renamed one more. The end-of-name
    rules repeat until none changes the name."""
    db = load_default()
    for name, final in (
        (
            "Ice Cap - articulated-otter-print-in-place-ice-cap20220326-63-10zttar",
            "Ice Cap - articulated otter print in place",
        ),
        ("The Examiner STL (1)", "The Examiner"),
        ("P57+BIS_stls (1)", "P57 Bis"),
        ("sliced+Little+no+ams_stls_(1)", "sliced Little no ams"),
    ):
        result = pack_key(name, db)
        assert result.name == final, name
        assert pack_key(final, db).name == final
    assert pack_key("The Examiner STL (1)", db).notes == (
        "Removed from the name: “STL”, “(1)”.",
    )


def test_rule_14_finds_words_between_any_separators_and_keeps_them():
    """Without this, an underscored name is one word lowered whole:
    `Mcfd_seashore_rescue_district_officer_e`."""
    assert _alone("MCFD_SEASHORE_RESCUE_DISTRICT_OFFICER_E", NameRule.SHOUTED) == (
        "MCFD_Seashore_Rescue_District_Officer_E"
    )
    assert _alone("NA_GB_FLAG TEAM", NameRule.SHOUTED) == "Na_GB_Flag Team"
    assert _alone("SPIDER-MAN", NameRule.SHOUTED) == "Spider-Man"


def test_rule_11_cuts_where_the_repeat_begins_and_leaves_no_separator_dangling():
    assert _library("Henry Porter - Dibly - Henry Porter") == "Henry Porter - Dibly"
    # The rest of the name keeps its spacing when the spaces switch is off.
    assert _alone("Mortal  Karnat - Roiden Mortal  Karnat", NameRule.TITLE_TWICE) == "Mortal  Karnat - Roiden"


def test_a_creator_tag_between_emoji_takes_them_and_its_separator_with_it():
    """`tridrob` is a creator tag. Before it was listed (marketing
    strings v4) the emoji went alone, swallowing the ` - ` before them:
    `Mey - Mai Valentine tridrob`."""
    assert _library("Mey - Mai Valentine - ⚙tridrob⚙") == "Mey - Mai Valentine"


def test_rule_11_keeps_a_title_that_follows_a_joining_word():
    """Cut, the name would be `Mortal Karnat - Shao Karr from`."""
    name = "Mortal Karnat - Shao Karr from Mortal Karnat"
    assert _alone(name, NameRule.TITLE_TWICE) == name
    assert _library(name) == name
    assert pack_key(name, load_default()).name == name


# --- rule 2 as three switches ---


def test_a_hyphen_whose_switch_is_off_stays_between_the_spaces_made_around_it():
    """Real names hold an underscore or a plus around a hyphen."""
    off = EVERY_RULE - {NameRule.HYPHENS}
    assert _library("Ronma_and_Pochan_-_DiKarooo3D", off) == "Ronma and Pochan - DiKarooo3D"
    assert _library("Moto - Harley+Donovans+-+Custom+Fat+Boy+style_@stl_nook", off) == (
        "Moto - Harley Donovans - Custom Fat Boy style"
    )
    assert _library("Stubby-Doe", off) == "Stubby-Doe"
    # On, the spaced ones stay all the same; a word's goes.
    assert _library("Moto - Harley+Donovans+-+Custom+Fat+Boy+style_@stl_nook") == (
        "Moto - Harley Donovans - Custom Fat Boy style"
    )
    assert _library("Stubby-Doe") == "Stubby Doe"


def test_a_separator_switched_into_a_space_at_either_end_goes():
    assert _alone("Caballeros del Zapatos_", NameRule.UNDERSCORES) == "Caballeros del Zapatos"


def test_the_spaces_switch_alone_touches_only_whitespace():
    assert _alone("Epic Boss -  Cynthia the Tide Goddess ", NameRule.SPACES) == "Epic Boss - Cynthia the Tide Goddess"
    assert _alone("Sumerian+Temple", NameRule.SPACES) == "Sumerian+Temple"


# --- rule 7 and Google Drive's part number ---


def test_drives_001_goes_with_its_timestamp():
    """A download in one part."""
    assert pack_key("vintage pistol-20181027T041651Z-001", load_default()).name == "vintage pistol"
    assert pack_key("January_2024_Release_Heathside_Miniatures_20240130T033148Z_001", load_default()).name == (
        "January 2024 Release Heathside Miniatures"
    )


def test_a_later_part_keeps_its_number_so_the_parts_of_a_set_stay_apart():
    """Drive splits a large folder into `-001`, `-002`, `-003`, each a
    complete zip. Taken too, the parts would all want one folder: `X`
    beside `X 002` is better than that."""
    db = load_default()
    assert pack_key("GHOST_RAVEN_BOC_JUNE_2023-20230619T082824Z-001", db).name == "Ghost Raven Boc June 2023"
    # A hyphen between two digits stays (the hyphen switch).
    assert pack_key("GHOST_RAVEN_BOC_JUNE_2023-20230619T082824Z-002", db).name == "Ghost Raven Boc June 2023-002"
    assert _library("GHOST_RAVEN_BOC_JUNE_2023-20230619T082824Z-002") == "Ghost Raven Boc June 2023-002"
    # Four digits are not Drive's part number.
    assert pack_key("Foo_20230619T082824Z_0012", db).name == "Foo 0012"


# --- a leading underscore ---


def test_a_library_pack_keeps_its_leading_underscore_and_a_download_does_not():
    """`_Pumpkins`, `_Keychains`, `_Wall_Hooks`: names sorted first on
    purpose, as `_UNSORTED` is."""
    assert _library("_Wall_Hooks") == "_Wall Hooks"
    assert _library("_Box Girl_") == "_Box Girl"
    assert _library("__Pumpkins") == "__Pumpkins"
    assert pack_key("_Wall_Hooks", load_default()).name == "Wall Hooks"
