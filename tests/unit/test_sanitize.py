import pytest

from omnichest3d.naming.marketing_strings import MarketingStringDB, MarketingStringEntry
from omnichest3d.naming.sanitize import (
    collapse_duplicated_title_suffix,
    collapse_whitespace,
    fillers_to_spaces,
    pack_key,
    smart_hyphens,
    strip_embedded_archive_format_words,
    strip_trailing_upload_hash,
    strip_emoji,
    strip_generated_timestamps,
    strip_trailing_stl_suffix,
    strip_trailing_windows_duplicate_suffix,
)


def _rule_two(name: str) -> str:
    """Rule 2's three switches, in the order pack_key applies them:
    underscores and plus signs, then hyphens, then whitespace. A hyphen
    between two digits stays (Smart hyphen adjustment), and an underscore
    there becomes one."""
    return collapse_whitespace(smart_hyphens(fillers_to_spaces(name)))


def test_strip_generated_timestamps_removes_iso8601_basic_suffix():
    name, found = strip_generated_timestamps("USS_Endeavours_NCC_1701_A_3D_Printing_Model_Assembly_20250105T221125Z")
    assert found == ["20250105T221125Z"]
    assert "20250105T221125Z" not in name
    assert name == "USS_Endeavours_NCC_1701_A_3D_Printing_Model_Assembly_"


def test_strip_generated_timestamps_no_trailing_z_still_matches():
    name, found = strip_generated_timestamps("export_20250105T221125")
    assert found == ["20250105T221125"]


def test_strip_generated_timestamps_no_match_returns_unchanged():
    name, found = strip_generated_timestamps("Jumping Weasel")
    assert name == "Jumping Weasel"
    assert found == []


def test_strip_generated_timestamps_does_not_touch_short_numbers():
    # A bare 4-digit year or other short numeric run is not a timestamp -
    # only the full 8-digit-T-6-digit ISO-8601-basic shape matches.
    name, found = strip_generated_timestamps("1949 Reed F-1 William La Sage")
    assert name == "1949 Reed F-1 William La Sage"
    assert found == []


def test_full_pipeline_strips_timestamp_then_collapses_filler_chars():
    stripped, _found = strip_generated_timestamps(
        "USS_Endeavours_NCC_1701_A_3D_Printing_Model_Assembly_20250105T221125Z"
    )
    assert _rule_two(stripped) == "USS Endeavours NCC 1701 A 3D Printing Model Assembly"


def test_strip_emoji_removes_single_emoji_and_leaves_note():
    name, found = strip_emoji("1949 Reed F-1 William La Sage 👊")
    assert found == ["👊"]
    assert "👊" not in name
    assert _rule_two(name) == "1949 Reed F 1 William La Sage"


def test_strip_emoji_multiple_and_mixed():
    name, found = strip_emoji("Happy 🎃 Halloween 👻 Pumpkin")
    assert found == ["🎃", "👻"]
    assert _rule_two(name) == "Happy Halloween Pumpkin"


def test_strip_emoji_no_match_returns_unchanged():
    name, found = strip_emoji("Ancient Cavern")
    assert name == "Ancient Cavern"
    assert found == []


def test_strip_emoji_does_not_touch_plain_ascii_or_accented_text():
    name, found = strip_emoji("kapesníky snowflake 1 часть")
    assert name == "kapesníky snowflake 1 часть"
    assert found == []


def test_strip_trailing_stl_suffix_plural():
    name, found = strip_trailing_stl_suffix("portapenne stls")
    assert name == "portapenne"
    assert found == ["stls"]


def test_strip_trailing_stl_suffix_singular():
    name, found = strip_trailing_stl_suffix("camp cubs pre supported stl")
    assert name == "camp cubs pre supported"
    assert found == ["stl"]


def test_strip_trailing_stl_suffix_is_case_insensitive():
    name, found = strip_trailing_stl_suffix("Walrus 1.3 STLS")
    assert name == "Walrus 1.3"
    assert found == ["STLS"]


def test_strip_trailing_stl_suffix_only_matches_at_the_end():
    # "stl" appearing mid-name (not as the final word) must be left alone.
    name, found = strip_trailing_stl_suffix("STL Viewer Stand")
    assert name == "STL Viewer Stand"
    assert found == []


def test_strip_trailing_stl_suffix_no_match_returns_unchanged():
    name, found = strip_trailing_stl_suffix("Ancient Cavern")
    assert name == "Ancient Cavern"
    assert found == []


def test_strip_trailing_stl_suffix_runs_after_filler_normalization():
    # Real archives use "_stls"/"-stls"/"+stls" - the rule only matches
    # a genuine space, so it must run on the already-normalized name.
    normalized = _rule_two("Windcatcher+v2t_stls")
    name, found = strip_trailing_stl_suffix(normalized)
    assert name == "Windcatcher v2t"
    assert found == ["stls"]


def test_strip_embedded_archive_format_word_dot_attached():
    name, found = strip_embedded_archive_format_words("1 6 Scale Rigborn Ca.zip 1 6 Scale Rigborn Ca")
    assert name == "1 6 Scale Rigborn Ca 1 6 Scale Rigborn Ca"
    assert found == [".zip"]


def test_strip_embedded_archive_format_word_standalone():
    name, found = strip_embedded_archive_format_words("1 6 Scale Rigborn Cu3D Pre Supported rar 1 6 Scale Rigborn Cu3D")
    assert name == "1 6 Scale Rigborn Cu3D Pre Supported 1 6 Scale Rigborn Cu3D"
    assert found == ["rar"]


def test_strip_embedded_archive_format_word_no_match():
    name, found = strip_embedded_archive_format_words("Ancient Cavern")
    assert name == "Ancient Cavern"
    assert found == []


def test_strip_embedded_archive_format_word_does_not_touch_real_words():
    # "7z" is an archive extension, but a bare "z" or unrelated numbers
    # should never trigger it - only a whole-word match counts.
    name, found = strip_embedded_archive_format_words("Zippy the Clown")
    assert name == "Zippy the Clown"
    assert found == []


def test_collapse_duplicated_title_suffix_exact_half_repeat():
    name, found = collapse_duplicated_title_suffix("1 6 Scale Rigborn Ca 1 6 Scale Rigborn Ca")
    assert name == "1 6 Scale Rigborn Ca"
    assert found == ["1 6 Scale Rigborn Ca"]


def test_collapse_duplicated_title_suffix_keeps_middle_content():
    name, found = collapse_duplicated_title_suffix(
        "1 6 Scale Rigborn Cu3D Pre Supported 1 6 Scale Rigborn Cu3D"
    )
    assert name == "1 6 Scale Rigborn Cu3D Pre Supported"
    assert found == ["1 6 Scale Rigborn Cu3D"]


def test_collapse_duplicated_title_suffix_no_repeat_returns_unchanged():
    name, found = collapse_duplicated_title_suffix("Ancient Cavern")
    assert name == "Ancient Cavern"
    assert found == []


def test_collapse_duplicated_title_suffix_ignores_single_coincidental_word():
    # A single shared word at both ends isn't enough to call it a
    # duplicated title - avoids false positives on common words.
    name, found = collapse_duplicated_title_suffix("The Mummy Returns The")
    assert name == "The Mummy Returns The"
    assert found == []


def test_collapse_duplicated_title_suffix_keeps_a_title_after_a_joining_word():
    # "from Mortal Karnat" says where Shao Karr is from.
    name, found = collapse_duplicated_title_suffix("Mortal Karnat - Shao Karr from Mortal Karnat")
    assert name == "Mortal Karnat - Shao Karr from Mortal Karnat"
    assert found == []
    # Capitals and a full stop do not hide the word.
    assert collapse_duplicated_title_suffix("Star Wars - Yola VS. Star Wars") == ("Star Wars - Yola VS. Star Wars", [])
    # Any other word before the repeat is the title's own.
    assert collapse_duplicated_title_suffix("Mortal Karnat - Roiden Mortal Karnat") == (
        "Mortal Karnat - Roiden",
        ["Mortal Karnat"],
    )


def test_full_rigborn_zip_pipeline():
    stripped, _ = strip_embedded_archive_format_words(_rule_two("1-6 Scale Rigborn Ca.zip - 1-6 Scale Rigborn Ca"))
    name, _ = collapse_duplicated_title_suffix(stripped)
    assert name == "1-6 Scale Rigborn Ca"


def test_full_rigborn_rar_pipeline():
    stripped, _ = strip_embedded_archive_format_words(
        _rule_two("1_6_Scale_Rigborn_Cu3D_Pre_Supported_rar_1_6_Scale_Rigborn_Cu3D")
    )
    name, _ = collapse_duplicated_title_suffix(stripped)
    assert name == "1-6 Scale Rigborn Cu3D Pre Supported"


def test_strip_trailing_windows_duplicate_suffix():
    name, found = strip_trailing_windows_duplicate_suffix("Complete Tea Set (1)")
    assert name == "Complete Tea Set"
    assert found == ["(1)"]


def test_strip_trailing_windows_duplicate_suffix_multi_digit():
    name, found = strip_trailing_windows_duplicate_suffix("Some Pack (23)")
    assert name == "Some Pack"
    assert found == ["(23)"]


def test_strip_trailing_windows_duplicate_suffix_leaves_inner_parenthetical():
    # Only the trailing "(1)" is a Windows dup-marker - the earlier
    # "(+16 Wands!!)" is real content and must survive.
    name, found = strip_trailing_windows_duplicate_suffix("Henry Porter Wand Collection ( 16 Wands!!) (1)")
    assert name == "Henry Porter Wand Collection ( 16 Wands!!)"
    assert found == ["(1)"]


def test_strip_trailing_windows_duplicate_suffix_no_match_returns_unchanged():
    name, found = strip_trailing_windows_duplicate_suffix("Ancient Cavern")
    assert name == "Ancient Cavern"
    assert found == []


def test_strip_trailing_windows_duplicate_suffix_does_not_match_non_numeric_parens():
    name, found = strip_trailing_windows_duplicate_suffix("Some Pack (final)")
    assert name == "Some Pack (final)"
    assert found == []


def test_pack_key_runs_rule_10_before_rule_11():
    """The order rule 10 and rule 11 have to be in, on the real name
    both docstrings cite. The two halves of the duplicated title are
    only adjacent once the "rar" wedged between them is gone, so a chain
    that collapsed first would find nothing to collapse and keep the
    whole doubled name."""
    db = MarketingStringDB(version=1, entries=())
    result = pack_key("1_6_Scale_Rigborn_Cu3D_Pre_Supported_rar_1_6_Scale_Rigborn_Cu3D", db)

    assert result.name == "1-6 Scale Rigborn Cu3D Pre Supported"
    assert result.key == "1 6 scale rigborn cu3d pre supported"
    assert result.notes == (
        "Removed from the name: “rar”, “1-6 Scale Rigborn Cu3D”.",
    )


def test_pack_key_reports_every_rule_that_fired_in_order():
    """Rule 3 first - it leaves the whitespace behind for rule 2 to
    collapse - then 7, 8 and 12. The note is what the pre-check
    prints, so its wording and its order are both part of the
    contract."""
    db = MarketingStringDB(
        version=7, entries=(MarketingStringEntry(pattern="@samplestl", match="at_prefix_token"),)
    )
    result = pack_key("Jumping+Weasel @samplestl 20250105T221125Z \U0001f44a (1)", db)

    assert result.name == "Jumping Weasel"
    assert result.notes == ("Removed from the name: “@samplestl”, “20250105T221125Z”, “\U0001f44a”, “(1)”.",)


def test_pack_key_reports_nothing_when_it_changed_nothing():
    db = MarketingStringDB(version=1, entries=())
    result = pack_key("Warriors of Rowan", db)
    assert (result.name, result.key, result.notes) == ("Warriors of Rowan", "warriors of rowan", ())


def test_pack_key_can_reduce_a_name_to_nothing():
    """It does not defend against that, and must not start: the only
    caller that can act on an empty name is planning/destination.py,
    which has its own fallback chain for exactly this (a folder called
    "" is the share root). A key of "" is harmless - it only ever fails
    to match."""
    db = MarketingStringDB(version=1, entries=())
    assert pack_key("7z", db).name == ""


# --- naming rule 13: the trailing upload id ---


def test_a_trailing_upload_id_is_stripped():
    """STLFlix (stlflix.com) appends five random bytes as ten hex
    characters to every file its platform serves. Without this the pack
    is called `Triceratops f85c8126fe`."""
    assert strip_trailing_upload_hash("Triceratops f85c8126fe") == ("Triceratops", ["f85c8126fe"])
    assert strip_trailing_upload_hash("Magnetic T Rex 4424a8d683") == ("Magnetic T Rex", ["4424a8d683"])


def test_an_all_digit_upload_id_is_still_an_upload_id():
    """`Soft_Panda_Bear_8053859190` ends in an id too: ten hex digits are
    all decimal about one time in a hundred. Requiring a letter would
    keep the suffix on exactly those."""
    assert strip_trailing_upload_hash("Soft Panda Bear 8053859190") == ("Soft Panda Bear", ["8053859190"])


def test_ten_is_exact_and_that_is_the_safety_margin():
    """Nine or eleven is not an upload id, and matching a *minimum*
    length would start eating the `207201485`-style numbers that really
    are part of a name. The anchor plus the required space is what makes
    the length exact: in `Foo abcdef12345` the last ten characters are
    not preceded by a space, so nothing matches."""
    for name in ("Foo abc123456", "Foo abc12345678", "Foo 12345678", "Foo abcdef12345"):
        assert len(name.rsplit(" ", 1)[1]) != 10, name
        assert strip_trailing_upload_hash(name) == (name, []), name
    # ...and exactly ten is taken.
    assert strip_trailing_upload_hash("Foo abc1234567") == ("Foo", ["abc1234567"])


def test_only_lowercase_hex_counts():
    """A deliberate narrowing: the convention is lowercase, and an
    uppercase run of ten is more likely to be part of a title."""
    assert strip_trailing_upload_hash("Foo ABCDEF1234") == ("Foo ABCDEF1234", [])
    assert strip_trailing_upload_hash("Foo abcdefghij") == ("Foo abcdefghij", [])


def test_an_id_in_the_middle_of_a_name_is_left_alone():
    """Anchored to the end. A ten-hex run inside a title is not a
    trailing upload id, and this rule has no business guessing at it."""
    assert strip_trailing_upload_hash("Foo f85c8126fe Bar") == ("Foo f85c8126fe Bar", [])


def test_rule_13_runs_after_rule_12_so_a_redownload_loses_both():
    """The realistic combination: the id is appended at upload, and
    Windows appends `(1)` when you download the same file twice - so the
    `(1)` is outside the id and has to go first for rule 13 to see it at
    all."""
    db = MarketingStringDB(version=1, entries=())
    result = pack_key("Triceratops_f85c8126fe (1)", db)
    assert result.name == "Triceratops"
    assert result.notes == ("Removed from the name: “(1)”, “f85c8126fe”.",)


def test_every_separator_reaches_rule_13_as_a_space():
    """`_`, `-` and `+` are all filler characters, and the real names use
    all three - so rule 2 has already turned every one of them into a
    space by the time this runs, and one pattern covers the lot."""
    db = MarketingStringDB(version=1, entries=())
    assert pack_key("Triceratops_f85c8126fe", db).name == "Triceratops"
    assert pack_key("otter-3d-model-07586860c2", db).name == "otter 3d model"
    assert pack_key("Melting Snowman Candy Dispenser b13068a360", db).name == "Melting Snowman Candy Dispenser"


# --- rule 14: a name that is shouted is said again in an ordinary voice ---


def _plain() -> MarketingStringDB:
    return MarketingStringDB(version=1, entries=())


def test_rule_14_says_a_shouted_name_in_an_ordinary_voice():
    """The shape of the archive this rule was asked for."""
    result = pack_key("ROPE_LANTERN_V3_CHESTNUTS+(ONE+PART,+NO+AMS,+ONE+COLOR)", _plain())

    assert result.name == "Rope Lantern V3 Chestnuts (One Part, No AMS, One Color)"
    assert result.notes == ("The whole name was in capitals, and now has ordinary ones.",)


def test_rule_14_leaves_a_name_that_is_only_partly_shouted():
    """The other real one. The capitals in it are somebody's decision
    about PART of the name, and nothing here can tell an emphasis worth
    keeping from one worth losing - so the test is the whole name."""
    result = pack_key("Popper and Olivia - UEL WINNER", _plain())

    assert result.name == "Popper and Olivia - UEL WINNER"
    assert result.notes == ()


def test_rule_14_keeps_a_word_with_a_digit_in_it():
    """A model number, a version or a droid - never a shouted word."""
    assert pack_key("LOGAN WITH X29", _plain()).name == "Logan With X29"
    assert pack_key("WH40K SPACE MARINE", _plain()).name == "WH40K Space Marine"
    assert pack_key("R2D2 AND C3PO", _plain()).name == "R2D2 And C3PO"


def test_rule_14_keeps_a_word_with_no_vowel_in_it():
    """TMNT, DC and TV are all real, and "Tmnt" is not an improvement on
    any of them."""
    assert pack_key("BANE_DC_COMICS", _plain()).name == "Bane DC Comics"
    assert pack_key("LIGHTHOUSE_DUNCAN_MALLORY_TV_SERIES", _plain()).name == (
        "Lighthouse Duncan Mallory TV Series"
    )
    assert pack_key("TMNT", _plain()).name == "TMNT"


def test_rule_14_keeps_the_initialisms_that_do_have_a_vowel():
    """The exception list, for the ones no test of shape can find."""
    assert pack_key("PUMPKIN NO AMS ONE COLOR", _plain()).name == "Pumpkin No AMS One Color"
    assert pack_key("PLA AND PETG VERSIONS", _plain()).name == "PLA And PETG Versions"


def test_rule_14_capitalizes_the_first_letter_not_the_first_character():
    """str.capitalize() would make "(ONE" into "(one" - the first LETTER
    is the one that carries the capital."""
    assert pack_key("(ONE PART) [TWO COLORS]", _plain()).name == "(One Part) [Two Colors]"


def test_rule_14_capitalizes_every_word_including_the_small_ones():
    """These names are in a dozen languages; a list of English function
    words to leave small would be wrong in eleven of them."""
    assert pack_key("GODS OF INDIA", _plain()).name == "Gods Of India"
    assert pack_key("SAKURA NO UMI", _plain()).name == "Sakura No Umi"


def test_rule_14_abandons_a_name_it_cannot_lower_cleanly():
    """Turkish "İ" lowers to "i" plus a COMBINING DOT ABOVE. A folder
    name that grew a combining mark on the way past is worse than one
    that is still shouted - and the whole name is left alone rather than
    half of it, so nothing comes out half-shouted."""
    result = pack_key("WİNTER D&D TABLETOP MİNİATURE", _plain())

    assert result.name == "WİNTER D&D TABLETOP MİNİATURE"
    assert result.notes == ()


def test_rule_14_runs_after_the_stripping_rules():
    """"PUMPKIN_V3_stls" is not shouted as it arrives - the suffix is
    lower case - and is shouted once rule 9 has taken the suffix off,
    which is when it matters."""
    result = pack_key("PUMPKIN_HOLDER_stls", _plain())

    assert result.name == "Pumpkin Holder"
    assert "The whole name was in capitals, and now has ordinary ones." in result.notes


def test_rule_14_does_not_change_what_two_names_are_compared_on():
    """The key is the name lowercased, so a pack accepted before this
    rule and the same pack arriving after it still meet."""
    before = pack_key("SIOUX", _plain())
    after = pack_key("Sioux", _plain())

    assert before.name == "Sioux"
    assert before.key == after.key == "sioux"


# --- a name Windows can open ---


def test_part1_takes_its_separator():
    """Rules 9, 12 and 13 take the separator before what they strip, and
    rule 10's `.part1` did not: `Foo_.part1` came out `Foo_`, which rule 2
    had already made `Foo ` - a folder Windows cannot open."""
    from omnichest3d.naming.sanitize import strip_first_volume_suffix

    assert strip_first_volume_suffix("Foo_.part1") == ("Foo", [".part1"])
    assert strip_first_volume_suffix("Foo - .PART01") == ("Foo", [".PART01"])
    assert strip_first_volume_suffix("Foo_zip.part1") == ("Foo_zip", [".part1"])
    assert pack_key("Foo_.part1", _plain()).name == "Foo"


@pytest.mark.parametrize(
    ("raw", "folder"),
    [
        ("Foo_.part1", "Foo"),
        ("Bar.", "Bar"),
        ("Baz_(1)", "Baz"),
        ("Qux...", "Qux"),
        ("Bar. (1)", "Bar"),
        ("Ice Cap 2.5", "Ice Cap 2.5"),
    ],
)
def test_final_name_never_ends_in_space_or_dot(raw, folder):
    """Windows drops a trailing space or dot from a path component, so a
    folder named `Foo ` or `Bar.` is one neither Explorer nor the helper can
    open over the share. Three downloads must not be filed as `Foo `, `Bar.`
    and `Baz`; a dot inside a name stays. The chain also settles in one
    pass: `Foo_.part1` gave `Foo `, and `Foo ` gave `Foo`."""
    result = pack_key(raw, _plain())

    assert result.name == folder
    assert pack_key(result.name, _plain()).name == folder


def test_the_last_step_runs_whatever_is_switched_on_and_says_so():
    """Not a switch: a library with every rule off still gets a name it
    can open, and the pre-check says what was taken. No switch made the
    change, so none is listed."""
    result = pack_key("_Qux.", _plain(), rules=(), keep_leading_underscore=True)

    assert result.name == "_Qux"
    assert result.rules == ()
    assert result.notes == ("Removed from the name: “.”.",)
