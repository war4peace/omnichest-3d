"""The store behind the pre-check's editable Tags column
(omnichest3d/planning/pack_tags.py)."""

import json
from pathlib import Path

import pytest

from omnichest3d.library_db.tags import TagRefused
from omnichest3d.planning import pack_tags


@pytest.fixture
def config_path(tmp_path):
    d = tmp_path / "config"
    d.mkdir()
    return d


def _add(config_path, unit_id="unit-1", name="Dragon", source_name="Dragon.zip"):
    return pack_tags.add(config_path, unit_id=unit_id, name=name, source_name=source_name)


def test_a_tag_survives_a_round_trip(config_path):
    _add(config_path)
    assert pack_tags.load(config_path) == {"unit-1": ["Dragon"]}


def test_the_order_they_were_typed_in_is_kept(config_path):
    """Not sorted: the first tag is the one the operator reached for
    first, and a list that reorders itself under them reads as a bug."""
    for name in ("Gambrel", "Dragon", "Articulated"):
        _add(config_path, name=name)

    assert pack_tags.load(config_path)["unit-1"] == ["Gambrel", "Dragon", "Articulated"]


def test_a_name_is_normalised_on_the_way_in(config_path):
    """`library_db.tags.normalize_tag_name` and nothing else - two
    normalisers that disagree is how a vocabulary grows four spellings
    of one word."""
    assert _add(config_path, name="  Star   Wars ") == "Star Wars"
    assert pack_tags.load(config_path)["unit-1"] == ["Star Wars"]


def test_the_same_tag_twice_is_not_two_chips(config_path):
    _add(config_path, name="Dragon")
    _add(config_path, name="Dragon")
    assert pack_tags.load(config_path)["unit-1"] == ["Dragon"]


def test_a_tag_differing_only_in_case_is_the_same_tag(config_path):
    """`tags.name` is COLLATE NOCASE, so these are one row in the
    database. Two chips here would become one row there, which is a
    disagreement the operator would see and could not explain."""
    _add(config_path, name="Dragon")
    _add(config_path, name="DRAGON")
    assert pack_tags.load(config_path)["unit-1"] == ["Dragon"]


def test_an_empty_name_is_refused(config_path):
    with pytest.raises(TagRefused):
        _add(config_path, name="   ")


def test_a_name_past_the_cap_is_refused(config_path):
    with pytest.raises(TagRefused):
        _add(config_path, name="x" * 65)


def test_a_unit_cannot_carry_more_than_the_cap(config_path):
    """Not a rule about the data model - a pack may carry any number
    (architecture.md) - but about the cell, which is a row in a table.
    The message says where the rest go."""
    for index in range(pack_tags.MAX_TAGS_PER_UNIT):
        _add(config_path, name=f"tag {index}")

    with pytest.raises(TagRefused) as raised:
        _add(config_path, name="one too many")

    assert "pack's own page" in str(raised.value)
    assert len(pack_tags.load(config_path)["unit-1"]) == pack_tags.MAX_TAGS_PER_UNIT


def test_removing_one_leaves_the_others(config_path):
    _add(config_path, name="Dragon")
    _add(config_path, name="Gambrel")

    assert pack_tags.remove(config_path, "unit-1", "Dragon") is True

    assert pack_tags.load(config_path)["unit-1"] == ["Gambrel"]


def test_removing_matches_case_insensitively(config_path):
    """The chip carries the name as typed, but the database would treat
    another casing as the same tag - a remove that only matched exactly
    would leave a chip nothing could get rid of."""
    _add(config_path, name="Dragon")

    assert pack_tags.remove(config_path, "unit-1", "DRAGON") is True
    assert pack_tags.load(config_path) == {}


def test_removing_the_last_one_leaves_no_entry(config_path):
    _add(config_path)
    pack_tags.remove(config_path, "unit-1", "Dragon")
    assert pack_tags.load(config_path) == {}


def test_removing_one_that_is_not_there_says_so(config_path):
    _add(config_path, name="Dragon")
    assert pack_tags.remove(config_path, "unit-1", "Gambrel") is False
    assert pack_tags.load(config_path)["unit-1"] == ["Dragon"]


def test_clearing_takes_them_all(config_path):
    _add(config_path, name="Dragon")
    _add(config_path, name="Gambrel")

    assert pack_tags.clear(config_path, "unit-1") is True
    assert pack_tags.load(config_path) == {}


def test_forget_drops_several_units_at_once(config_path):
    _add(config_path, unit_id="a", name="Dragon")
    _add(config_path, unit_id="b", name="Gambrel")
    _add(config_path, unit_id="c", name="Skeleton")

    assert pack_tags.forget(config_path, ["a", "c"]) == 2
    assert set(pack_tags.load(config_path)) == {"b"}


def test_one_unit_s_tags_do_not_disturb_another_s(config_path):
    _add(config_path, unit_id="a", name="Dragon")
    _add(config_path, unit_id="b", name="Gambrel")
    pack_tags.remove(config_path, "a", "Dragon")

    assert pack_tags.load(config_path) == {"b": ["Gambrel"]}


# --- nothing here trusts the file ------------------------------------


def test_a_hand_edited_name_is_validated_on_the_way_out_too(config_path):
    """Both ends, like every other file in this folder: a file somebody
    edited must not introduce a name a legal edit could not have
    produced."""
    pack_tags.path_for(config_path).write_text(
        json.dumps(
            {
                "version": 1,
                "tags": [
                    {"unit_id": "u", "names": ["  Star   Wars ", "", "x" * 200, "Dragon"]}
                ],
            }
        ),
        encoding="utf-8",
    )

    assert pack_tags.load(config_path) == {"u": ["Star Wars", "Dragon"]}


def test_an_unreadable_file_costs_its_own_contents_and_nothing_else(config_path):
    """This is on the read path of every pre-check and every run - a
    truncated file must not take one down."""
    pack_tags.path_for(config_path).write_text("{ not json", encoding="utf-8")

    assert pack_tags.load(config_path) == {}
    # …and the next edit rewrites it whole.
    _add(config_path)
    assert pack_tags.load(config_path) == {"unit-1": ["Dragon"]}


def test_a_missing_file_is_simply_no_tags(config_path):
    assert pack_tags.load(config_path) == {}
    assert pack_tags.forget(config_path, ["anything"]) == 0


def test_entries_of_the_wrong_shape_are_skipped_not_fatal(config_path):
    pack_tags.path_for(config_path).write_text(
        json.dumps(
            {
                "version": 99,
                "tags": [
                    "not a dict",
                    {"names": ["no unit id"]},
                    {"unit_id": "u", "names": "not a list"},
                    {"unit_id": "v", "names": ["Dragon", 7]},
                ],
            }
        ),
        encoding="utf-8",
    )

    # An unknown version still loads: every entry is validated on its
    # own, and refusing the whole file would drop decisions a person made.
    assert pack_tags.load(config_path) == {"v": ["Dragon"]}


def test_the_file_is_written_whole_and_never_half_read(config_path):
    _add(config_path)
    path = pack_tags.path_for(config_path)

    assert path.is_file()
    assert not Path(str(path) + ".partial").exists()
    assert json.loads(path.read_text())["version"] == pack_tags.VERSION
