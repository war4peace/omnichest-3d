import pytest

from omnichest3d.library_db import Term
from omnichest3d.webui.search_query import (
    extension_to_like,
    glob_to_like,
    parse_search_query,
    split_terms,
    with_filter,
)


def test_a_bare_word_searches_everything():
    """A loose search is comprehensive and a key is disciplined, so a
    bare term is its own list - it matches the pack name, the category,
    the tags and the model file names."""
    q = parse_search_query("dragon")
    assert q.any_terms == [Term("dragon")]
    assert q.name_terms == []


def test_multiple_bare_words_and_together():
    q = parse_search_query("dragon egg")
    assert q.any_terms == [Term("dragon"), Term("egg")]


def test_quoted_value_is_one_token():
    q = parse_search_query('name:"Dragon Egg"')
    assert q.name_terms == [Term("Dragon Egg")]


def test_each_key_fills_its_own_field():
    """The text keys narrow what a bare term unions."""
    q = parse_search_query("name:dragon tag:canon model:base file:seat.ctb ext:pdf")
    assert q.name_terms == [Term("dragon")]
    assert q.tag_terms == [Term("canon")]
    assert q.model_terms == [Term("base")]
    assert q.file_terms == [Term("seat.ctb")]
    assert q.ext_terms == [Term("pdf")]
    assert q.any_terms == []


@pytest.mark.parametrize("typed", ["ext:ctb", "ext:.ctb", "ext:*.ctb", "EXT:ctb"])
def test_an_extension_is_read_with_or_without_its_dot(typed):
    q = parse_search_query(typed)

    assert q.ext_terms == [Term("ctb")]
    assert q.unrecognized == []


def test_an_extension_of_two_parts_and_its_opposite():
    assert parse_search_query("ext:.gcode.3mf").ext_terms == [Term("gcode.3mf")]
    assert parse_search_query("ext:!.ctb").ext_terms == [Term("ctb", negated=True)]


@pytest.mark.parametrize("typed", ["ext:.", "ext:*.", "ext:!."])
def test_a_dot_alone_is_no_extension(typed):
    q = parse_search_query(typed)

    assert q.ext_terms == []
    assert q.unrecognized == [typed]


def test_an_extension_is_a_pattern_with_nothing_around_it():
    """`ext:ctb` must not find `seat.ctbx`, as `model:ctb` may."""
    assert extension_to_like("ctb") == "ctb"
    assert extension_to_like("st*") == "st%"
    assert extension_to_like("x_t") == r"x\_t"


def test_type_key_valid_value():
    q = parse_search_query("type:resin")
    assert q.technologies == [Term("resin")]


def test_type_key_invalid_value_is_unrecognized():
    q = parse_search_query("type:vinyl")
    assert q.technologies == []
    assert q.unrecognized == ["type:vinyl"]


def test_status_key_valid_value():
    q = parse_search_query("status:failed")
    assert q.statuses == [Term("failed")]


def test_status_key_invalid_value_is_unrecognized():
    q = parse_search_query("status:pending")
    assert q.statuses == []
    assert q.unrecognized == ["status:pending"]


def test_fav_key_true_values():
    for v in ["yes", "true", "1"]:
        assert parse_search_query(f"fav:{v}").favorite is True


def test_fav_key_false_values():
    for v in ["no", "false", "0"]:
        assert parse_search_query(f"fav:{v}").favorite is False


def test_fav_key_invalid_value_is_unrecognized():
    q = parse_search_query("fav:maybe")
    assert q.favorite is None
    assert q.unrecognized == ["fav:maybe"]


def test_wish_key():
    assert parse_search_query("wish:yes").wishlist is True
    assert parse_search_query("wish:no").wishlist is False


def test_in_key_collects_a_category():
    q = parse_search_query("in:Fantasy")
    assert q.categories == [Term("Fantasy")]


def test_unrecognized_key():
    q = parse_search_query("color:blue")
    assert q.unrecognized == ["color:blue"]
    assert q.any_terms == []


def test_combined_query():
    q = parse_search_query("in:Fantasy name:Dragon* type:resin")
    assert q.categories == [Term("Fantasy")]
    assert q.name_terms == [Term("Dragon*")]
    assert q.technologies == [Term("resin")]


def test_multiple_same_key_terms_preserved():
    q = parse_search_query("name:dragon name:red")
    assert q.name_terms == [Term("dragon"), Term("red")]


def test_empty_query():
    q = parse_search_query("")
    assert q.text_terms == []
    assert q.technologies == []


def test_whitespace_only_query():
    q = parse_search_query("   ")
    assert q.text_terms == []


def test_unbalanced_quotes_falls_back_to_whitespace_split():
    q = parse_search_query('name:"unterminated')
    # must not raise - naive split is an acceptable degraded result
    assert q.text_terms or q.unrecognized


# --- glob_to_like ---



def test_split_terms_has_no_key_grammar():
    """The pack page's box. Same tokenizer as the one above - a quoted
    phrase is one term - but `type:resin` is a term too, because inside
    one pack there is nothing for a key to narrow and a token that
    vanishes silently is worse than one that plainly matches nothing."""
    assert split_terms('upright "m60 gunner" type:resin') == ["upright", "m60 gunner", "type:resin"]
    assert split_terms("   ") == []
    assert split_terms('unbalanced "quote') == ["unbalanced", '"quote']

def test_glob_to_like_no_wildcard_wraps_substring():
    assert glob_to_like("dragon") == "%dragon%"


def test_glob_to_like_star_becomes_percent():
    # The redundant-looking doubled %% is deliberate: the substring wrap
    # is unconditional, because deciding it from the term's own last
    # character cannot tell a wildcard % from an escaped literal one
    # (\%), and getting that wrong re-anchors the pattern. LIKE treats
    # %% and % identically, so the cheap rule is the correct one.
    assert glob_to_like("Dragon*") == "%Dragon%%"
    assert glob_to_like("*Dragon") == "%%Dragon%"


def test_glob_to_like_question_mark_becomes_underscore():
    assert glob_to_like("dra?on") == "%dra_on%"


def test_a_wildcard_no_longer_anchors_the_pattern():
    """LIKE tests the WHOLE string, so a pattern that is not wrapped on
    both ends is an anchored one: `michael%` means "starts with
    michael", which is narrower than plain `michael` rather than wider.
    Every translated term is wrapped, wildcard or not."""
    for raw in ("michael*", "*michael", "warden*jameson", "dra?on", "michael"):
        pattern = glob_to_like(raw)
        assert pattern.startswith("%"), raw
        assert pattern.endswith("%"), raw


def test_glob_to_like_escapes_literal_percent_and_underscore():
    assert glob_to_like("50%_off") == "%50\\%\\_off%"


def test_glob_to_like_escapes_literal_backslash():
    assert glob_to_like("a\\b") == "%a\\\\b%"


# --- starts: (the A-Z strip) ---


def test_starts_takes_one_letter_case_folded():
    assert parse_search_query("starts:d").starts == [Term("D")]
    assert parse_search_query("starts:D").starts == [Term("D")]


def test_starts_takes_the_other_bucket():
    assert parse_search_query("starts:#").starts == [Term("#")]


def test_starts_rejects_anything_that_is_not_a_bucket():
    """A prefix is `name:`'s job; the strip has 27 buttons and no more.
    An unrecognized value narrows nothing and is reported back, like
    every other bad filter value."""
    for raw in ("starts:dr", "starts:3", "starts:!"):
        parsed = parse_search_query(raw)
        assert parsed.starts == [], raw
        assert parsed.unrecognized == [raw], raw


# --- with_filter (what the filter row's links are built from) ---


def test_with_filter_sets_replaces_and_removes():
    assert with_filter("dragon", "starts", "D") == "dragon starts:D"
    assert with_filter("dragon starts:M", "starts", "D") == "dragon starts:D"
    assert with_filter("dragon starts:M", "starts", None) == "dragon"
    assert with_filter("", "starts", "D") == "starts:D"
    assert with_filter("starts:M", "starts", None) == ""


def test_with_filter_leaves_everything_else_alone():
    # Including a token this module does not understand - the user is
    # probably part-way through typing it.
    assert with_filter("dragon color:blue fav:yes", "starts", "D") == "dragon color:blue fav:yes starts:D"


def test_with_filter_writes_back_what_the_tokenizer_reads_as_typed():
    """A `!` or a wildcard is no reason to quote: `type:!resin` must not
    become `type:!"resin"` after the next chip."""
    assert with_filter("!dragon type:!resin name:warden*jameson", "starts", "D") == (
        "!dragon type:!resin name:warden*jameson starts:D"
    )
    assert with_filter("", "in", "!New") == "in:!New"
    assert with_filter("", "in", "Star Wars") == 'in:"Star Wars"'
    assert with_filter('in:!"Star Wars"', "starts", "D") == 'in:!"Star Wars" starts:D'


def test_with_filter_round_trips_a_value_with_spaces():
    written = with_filter("dragon", "in", "Movies and TV")

    assert written == 'dragon in:"Movies and TV"'
    assert parse_search_query(written).categories == [Term("Movies and TV")]


def test_with_filter_round_trips_a_value_holding_quotes():
    written = with_filter("", "in", 'Warden "special" edition')

    assert parse_search_query(written).categories == [Term('Warden "special" edition')]


def test_with_filter_survives_an_unbalanced_quote_in_the_box():
    # Reached on every keystroke, so it must not raise mid-typing.
    assert "starts:D" in with_filter('name:"unterminated', "starts", "D")


# The box took whatever a browser would send. Every term becomes a SQL
# clause and an FTS probe, so three inputs that nobody types were an HTTP
# 500 or a held worker thread at target scale.


def test_a_nul_is_dropped_before_a_term_is_built():
    """`?q=dragon%00egg` was `OperationalError: unterminated string` -
    SQLite's C API stops at the NUL inside the FTS MATCH expression and
    leaves the quoting open. Nothing can be searched for with a NUL in
    it, so it goes."""
    q = parse_search_query("dragon\x00egg")

    assert q.any_terms == [Term("dragonegg")]
    assert split_terms("dragon\x00egg") == ["dragonegg"]


def test_a_query_longer_than_the_cap_is_cut_before_it_is_tokenized():
    """1,200 three-letter terms returned "Expression tree is too large
    (maximum depth 1000)". The cap is on the raw string, so it bounds
    both boxes at once."""
    q = parse_search_query(" ".join(f"a{n:02d}" for n in range(1200)))

    assert len(q.text_terms) + len(q.unrecognized) < 200
    assert len(split_terms(" ".join(f"a{n:02d}" for n in range(1200)))) < 200


def test_only_the_first_twelve_text_terms_are_searched_for():
    """400 two-letter terms held a worker thread for 17 s: each one is a
    probe, and an unindexable one is a scan. The rest are reported as
    dropped rather than quietly answering a different question."""
    q = parse_search_query(" ".join(f"term{n}" for n in range(20)))

    assert q.any_terms == [Term(f"term{n}") for n in range(12)]
    assert q.unrecognized == [f"term{n}" for n in range(12, 20)]


def test_the_cap_counts_every_kind_of_term_together():
    """Twelve `model:` terms cost what twelve bare ones do, so the cap
    is over all of them - and it takes from the longest list first, so a
    box holding one deliberate `tag:` and thirty pasted words keeps the
    deliberate one."""
    q = parse_search_query("tag:canon " + " ".join(f"term{n}" for n in range(20)))

    assert q.tag_terms == [Term("canon")]
    assert len(q.text_terms) == 12
    assert len(q.any_terms) == 11


def test_the_cap_counts_files_and_extensions():
    """Each is a look through the names of all files."""
    q = parse_search_query(" ".join(f"file:name{n} ext:e{n}" for n in range(10)))

    assert len(q.text_terms) == 12
    assert len(q.file_terms) == len(q.ext_terms) == 6


def test_the_term_cap_does_not_touch_the_keys_beside_it():
    q = parse_search_query("type:resin " + " ".join(f"term{n}" for n in range(20)))

    assert q.technologies == [Term("resin")]
    assert len(q.text_terms) == 12


# --- negation ------------------------------------------


def test_a_leading_bang_negates_a_bare_term():
    q = parse_search_query("!dragon")

    assert q.any_terms == [Term("dragon", negated=True)]
    assert q.unrecognized == []


@pytest.mark.parametrize("raw,field,expected", [
    ('in:!"Star Wars"', "categories", Term("Star Wars", negated=True)),
    ("name:!dragon", "name_terms", Term("dragon", negated=True)),
    ("tag:!canon", "tag_terms", Term("canon", negated=True)),
    ("model:!base", "model_terms", Term("base", negated=True)),
    ("file:!base", "file_terms", Term("base", negated=True)),
    ("ext:!ctb", "ext_terms", Term("ctb", negated=True)),
])
def test_every_key_that_matches_text_takes_the_bang(raw, field, expected):
    """And so do the ones that name a state (see the test below)."""
    assert getattr(parse_search_query(raw), field) == [expected]


def test_a_word_and_a_negated_category_parse_as_two_filters():
    """Packs containing SV3D that are NOT in the Star Wars category."""
    q = parse_search_query('SV3D in:!"Star Wars"')

    assert q.any_terms == [Term("SV3D")]
    assert q.categories == [Term("Star Wars", negated=True)]


@pytest.mark.parametrize("raw,field,expected", [
    ("type:!resin", "technologies", Term("resin", negated=True)),
    ("status:!none", "statuses", Term("none", negated=True)),
    ("starts:!A", "starts", Term("A", negated=True)),
])
def test_the_enumerated_keys_take_the_bang_too(raw, field, expected):
    """A filter that names a state takes a `!` too: somebody with only
    an FDM printer wants the resin packs gone, and `type:fdm` is a
    different query - it is the packs somebody has classified."""
    q = parse_search_query(raw)

    assert getattr(q, field) == [expected]
    assert q.unrecognized == []


def test_a_key_said_twice_is_two_filters_and_chooses_nothing():
    """The second wrote over the first with no word of it. No chip is
    lit, since none alone is the filter; pressing one writes it in place
    of both."""
    q = parse_search_query("type:!resin type:!fdm status:failed status:successful starts:A starts:!B")

    assert q.technologies == [Term("resin", negated=True), Term("fdm", negated=True)]
    assert q.statuses == [Term("failed"), Term("successful")]
    assert q.starts == [Term("A"), Term("B", negated=True)]
    assert (q.selected_technology, q.selected_status, q.selected_start) == (None, None, None)
    assert parse_search_query("type:fdm").selected_technology == "fdm"
    assert with_filter("type:!resin type:!fdm dragon", "type", "resin") == "dragon type:resin"


@pytest.mark.parametrize("raw,field,expected", [
    ("fav:!yes", "favorite", False),
    ("fav:!no", "favorite", True),
    ("wish:!no", "wishlist", True),
    ("wish:!yes", "wishlist", False),
])
def test_a_bang_on_a_two_valued_key_is_folded_into_its_other_value(raw, field, expected):
    """`fav:` and `wish:` have two values, so `fav:!yes` is not a new
    state - it IS `fav:no`, and carrying the negation would make every
    reader handle a combination that means something already spellable."""
    assert getattr(parse_search_query(raw), field) is expected


@pytest.mark.parametrize("raw", ["type:!vinyl", "status:!printed", "starts:!AB", "fav:!maybe"])
def test_a_bang_does_not_make_a_bad_value_good(raw):
    """The bang comes off first and what is left is validated exactly as
    it was before negation existed."""
    q = parse_search_query(raw)

    assert q.unrecognized == [raw]


def test_a_doubled_bang_is_a_literal_one():
    """The one escape in the grammar, for a folder named to sort first."""
    assert parse_search_query("in:!!New").categories == [Term("!New")]
    assert parse_search_query("!!New").any_terms == [Term("!New")]


@pytest.mark.parametrize("raw", ["!", "in:!", "name:!"])
def test_a_bang_with_nothing_after_it_is_a_typo(raw):
    q = parse_search_query(raw)

    assert q.unrecognized == [raw]
    assert q.text_terms == [] and q.categories == []


def test_a_bang_inside_a_term_is_ordinary_text():
    assert parse_search_query("wow!").any_terms == [Term("wow!")]
    assert parse_search_query("name:oh!no").name_terms == [Term("oh!no")]


def test_the_box_writes_a_negated_category_back_the_way_it_was_typed():
    """`in:"!Star Wars"` parses identically and reads like a category
    whose name begins with a bang, so the bang stays outside."""
    written = with_filter('in:!"Star Wars"', "starts", "M")

    assert written == 'in:!"Star Wars" starts:M'
    assert parse_search_query(written).categories == [Term("Star Wars", negated=True)]


def test_a_dropped_term_is_reported_as_it_was_typed():
    """The cap's overflow list is printed to the reader, so it holds
    text rather than a dataclass repr."""
    q = parse_search_query(" ".join(f"!term{n}" for n in range(14)))

    assert len(q.text_terms) == 12
    assert q.unrecognized == ["!term12", "!term13"]
