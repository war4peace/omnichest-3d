from omnichest3d.naming.marketing_strings import load_default, load_with_override


def test_default_db_has_seeded_real_handles():
    db = load_default()
    assert db.version == 4
    patterns_by_match = {e.match for e in db.entries}
    assert "at_prefix_token" in patterns_by_match  # generic @handle rule
    patterns = {e.pattern for e in db.entries}
    assert "t.me_MOXOMOR_aka" in patterns  # no "@" at all - can't be caught generically


def test_strip_removes_at_handle_via_generic_rule():
    db = load_default()
    result, matched = db.strip("Warden - Jurasic Park Diorama @samplestl")
    assert "@samplestl" not in result
    assert matched == ["@samplestl"]


def test_strip_at_handle_at_front_of_name():
    db = load_default()
    result, matched = db.strip("@Paper_3D_STL Lilith Dahlia")
    assert result.strip() == "Lilith Dahlia"
    assert matched == ["@Paper_3D_STL"]


def test_strip_at_handle_in_middle_of_name():
    db = load_default()
    result, matched = db.strip("Snake_@stl_nook")
    assert "@" not in result
    assert matched == ["@stl_nook"]


def test_strip_multiple_at_handles():
    db = load_default()
    result, matched = db.strip("Model @foo extra @bar")
    assert "@" not in result
    assert matched == ["@foo", "@bar"]


def test_strip_preserves_original_casing_of_matched_token():
    db = load_default()
    result, matched = db.strip("Walnut+Chomper @Plasttt3D")
    assert matched == ["@Plasttt3D"]


def test_strip_no_match_returns_unchanged():
    db = load_default()
    result, matched = db.strip("Ancient Cavern")
    assert result == "Ancient Cavern"
    assert matched == []


def test_strip_hehestl_with_nom_img_junk_phrase():
    db = load_default()
    result, matched = db.strip("Alex Luis Armstrong nom img@hehestl")
    assert result == "Alex Luis Armstrong"
    assert matched == [" nom img@hehestl"]


def test_strip_hehestl_with_img_nom_junk_phrase():
    db = load_default()
    result, matched = db.strip("Vera - Captain_s New Guitar img nom@hehestl")
    assert result == "Vera - Captain_s New Guitar"
    assert matched == [" img nom@hehestl"]


def test_strip_hehestl_with_bare_img_junk_phrase():
    db = load_default()
    result, matched = db.strip("Bruno img@hehestl")
    assert result == "Bruno"
    assert matched == [" img@hehestl"]


def test_strip_hehestl_longer_phrase_not_shadowed_by_shorter_one():
    # " img@hehestl" is a literal substring of " nom img@hehestl" - if
    # checked first it would only eat the "img@hehestl" tail and leave
    # "nom" stranded. Entry order in the default DB must try the longer,
    # more specific phrases first.
    db = load_default()
    result, matched = db.strip("Chibi Biscuit the Careless Fox nom img@hehestl")
    assert result == "Chibi Biscuit the Careless Fox"
    assert "nom" not in result
    assert matched == [" nom img@hehestl"]


def test_strip_bare_hehestl_still_works_via_generic_rule():
    db = load_default()
    result, matched = db.strip("camp_cubs_no_supports@hehestl")
    assert result == "camp_cubs_no_supports"
    assert matched == ["@hehestl"]


def test_tridrob_is_a_creator_tag_without_its_at_too():
    """One library's `⚙tridrob⚙` is the handle the other 17 names carry
    as `@tridrob`, which only the generic rule caught."""
    db = load_default()
    result, matched = db.strip("Mey - Mai Valentine - ⚙tridrob⚙")
    assert result == "Mey - Mai Valentine - ⚙⚙"
    assert matched == ["tridrob"]


def test_a_bare_handle_comes_after_the_generic_rule_so_no_at_is_left():
    # Listed before it, "tridrob" would take the word out of "@tridrob"
    # and leave the "@", which the generic rule no longer matches.
    db = load_default()
    result, matched = db.strip("Monument - @tridrob")
    assert result == "Monument - "
    assert matched == ["@tridrob"]


def test_override_file_used_when_present(tmp_path):
    override = tmp_path / "marketing_strings.json"
    override.write_text(
        '{"version": 2, "entries": [{"pattern": "TESTMARK", "match": "substring", "case_sensitive": false}]}'
    )
    db = load_with_override(tmp_path)
    assert db.version == 2
    result, matched = db.strip("Foo TESTMARK Bar")
    assert matched == ["TESTMARK"]


def test_override_absent_falls_back_to_default(tmp_path):
    db = load_with_override(tmp_path)
    assert db.version == 4
