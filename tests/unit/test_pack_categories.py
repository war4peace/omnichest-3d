"""The store behind the pre-check's editable Category column
(omnichest3d/planning/pack_categories.py)."""

import json

import pytest

from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.planning import pack_categories
from omnichest3d.planning.pack_categories import CategoryRefused


@pytest.fixture
def config_path(tmp_path):
    d = tmp_path / "config"
    d.mkdir()
    return d


def _set(config_path, category, unit_id="unit-1"):
    return pack_categories.set_for(
        config_path, unit_id=unit_id, category=category, source_name="Dragon.zip"
    )


def test_a_category_survives_a_round_trip(config_path):
    assert _set(config_path, "Fantasy") == "Fantasy"
    assert pack_categories.load(config_path) == {"unit-1": "Fantasy"}


def test_choosing_the_default_is_un_choosing(config_path):
    """`_UNSORTED` is where every pack goes without anybody deciding, so
    an entry saying it would be a decision nobody remembers making."""
    _set(config_path, "Fantasy")

    assert _set(config_path, UNSORTED_CATEGORY_NAME) == UNSORTED_CATEGORY_NAME
    assert pack_categories.load(config_path) == {}


def test_the_default_in_another_case_is_still_the_default(config_path):
    _set(config_path, "Fantasy")
    _set(config_path, "_unsorted")
    assert pack_categories.load(config_path) == {}


def test_an_empty_box_is_the_default_too(config_path):
    """The box shows `_UNSORTED` as its placeholder, so clearing it is
    choosing what it shows."""
    _set(config_path, "Fantasy")
    assert _set(config_path, "   ") == UNSORTED_CATEGORY_NAME
    assert pack_categories.load(config_path) == {}


@pytest.mark.parametrize(
    "bad",
    ["../escape", "a/b", ".hidden", "_img_", "_orphaned_2026_09_22"],
)
def test_a_category_is_refused_by_the_rule_every_folder_name_obeys(config_path, bad):
    """library_moves.refuse_bad_component - the same function Change
    category... validates with. A category is a FOLDER: `..` would leave
    the share, and a dot-prefixed or reserved name is one reconcile skips,
    so the pack would never be seen again."""
    with pytest.raises(CategoryRefused):
        _set(config_path, bad)
    assert pack_categories.load(config_path) == {}


def test_a_name_typed_in_another_case_takes_the_existing_spelling():
    """`packs.category` and the share are both case-sensitive, so
    `fantasy` beside `Fantasy` would be a second folder and a second
    category nothing would ever merge."""
    known = ["Animals", "Fantasy", "Star Wars"]
    assert pack_categories.canonical("fantasy", known) == "Fantasy"
    assert pack_categories.canonical("STAR WARS", known) == "Star Wars"
    assert pack_categories.canonical("Brand New", known) == "Brand New"


def test_forget_drops_the_units_a_run_consumed(config_path):
    _set(config_path, "Fantasy", unit_id="a")
    _set(config_path, "Animals", unit_id="b")

    assert pack_categories.forget(config_path, ["a"]) == 1
    assert pack_categories.load(config_path) == {"b": "Animals"}


def test_a_hand_edited_file_is_validated_on_the_way_out_too(config_path):
    """Both ends: a file somebody edited must not introduce a folder name
    a legal edit could not have produced - it is one `..` away from a
    path that leaves the share."""
    pack_categories.path_for(config_path).write_text(
        json.dumps(
            {
                "version": 1,
                "categories": [
                    {"unit_id": "evil", "category": "../../etc"},
                    {"unit_id": "default", "category": "_UNSORTED"},
                    {"unit_id": "fine", "category": "Fantasy"},
                    {"unit_id": "", "category": "Animals"},
                    "not a dict",
                ],
            }
        ),
        encoding="utf-8",
    )

    assert pack_categories.load(config_path) == {"fine": "Fantasy"}


def test_an_unreadable_file_costs_its_own_contents_and_nothing_else(config_path):
    pack_categories.path_for(config_path).write_text("{ not json", encoding="utf-8")

    assert pack_categories.load(config_path) == {}
    _set(config_path, "Fantasy")
    assert pack_categories.load(config_path) == {"unit-1": "Fantasy"}
