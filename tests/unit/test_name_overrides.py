"""The store behind the pre-check's editable Renamed column
(omnichest3d/planning/name_overrides.py)."""

import json

import pytest

from omnichest3d.planning import name_overrides


@pytest.fixture
def config_path(tmp_path):
    d = tmp_path / "config"
    d.mkdir()
    return d


def test_a_name_survives_a_round_trip(config_path):
    name_overrides.set_name(
        config_path, unit_id="abc123", name="Heron Bambu 7 colors version 2", source_name="Heron bambu 7 colors v2"
    )
    assert name_overrides.load(config_path) == {"abc123": "Heron Bambu 7 colors version 2"}


def test_setting_the_same_unit_twice_replaces_rather_than_appends(config_path):
    name_overrides.set_name(config_path, unit_id="abc", name="First", source_name="src")
    name_overrides.set_name(config_path, unit_id="abc", name="Second", source_name="src")
    assert name_overrides.load(config_path) == {"abc": "Second"}
    stored = json.loads(name_overrides.path_for(config_path).read_text())
    assert len(stored["overrides"]) == 1


def test_the_file_records_the_source_name_for_a_human_reading_it(config_path):
    name_overrides.set_name(config_path, unit_id="abc", name="Triceratops", source_name="Triceratops_f85c8126fe")
    stored = json.loads(name_overrides.path_for(config_path).read_text())
    entry = stored["overrides"][0]
    assert entry["source_name"] == "Triceratops_f85c8126fe"
    assert entry["set_at"]
    assert stored["version"] == name_overrides.VERSION


def test_a_name_is_cleaned_on_the_way_in(config_path):
    returned = name_overrides.set_name(config_path, unit_id="abc", name="  Padded  ", source_name="src")
    assert returned == "Padded"
    assert name_overrides.load(config_path) == {"abc": "Padded"}


@pytest.mark.parametrize("bad", ["", "   ", ".", "..", "a/b", ".hidden", "_img_", "x" * 300])
def test_an_illegal_name_is_refused(config_path, bad):
    with pytest.raises(name_overrides.NameRefused):
        name_overrides.set_name(config_path, unit_id="abc", name=bad, source_name="src")


def test_an_illegal_name_hand_edited_into_the_file_is_dropped_on_load(config_path, caplog):
    # The file is one `"name": "../.."` away from a path outside the
    # share, so load() re-validates what set_name already validated.
    name_overrides.path_for(config_path).write_text(
        json.dumps(
            {
                "version": 1,
                "overrides": [
                    {"unit_id": "good", "name": "Fine", "source_name": "x"},
                    {"unit_id": "bad", "name": "../../etc", "source_name": "y"},
                ],
            }
        )
    )
    assert name_overrides.load(config_path) == {"good": "Fine"}


def test_an_unreadable_file_costs_the_names_in_it_and_nothing_else(config_path):
    name_overrides.path_for(config_path).write_text("{ this is not json")
    assert name_overrides.load(config_path) == {}


def test_no_file_at_all_is_not_an_error(config_path):
    assert name_overrides.load(config_path) == {}
    assert name_overrides.clear(config_path, "nobody") is False
    assert name_overrides.forget(config_path, ["nobody"]) == 0


def test_clear_puts_the_automatic_name_back(config_path):
    name_overrides.set_name(config_path, unit_id="abc", name="Typed", source_name="src")
    assert name_overrides.clear(config_path, "abc") is True
    assert name_overrides.load(config_path) == {}
    assert name_overrides.clear(config_path, "abc") is False


def test_forget_drops_only_the_units_it_is_given(config_path):
    name_overrides.set_name(config_path, unit_id="spent", name="Gone", source_name="a")
    name_overrides.set_name(config_path, unit_id="kept", name="Still here", source_name="b")
    assert name_overrides.forget(config_path, ["spent", "never-existed"]) == 1
    assert name_overrides.load(config_path) == {"kept": "Still here"}


def test_forget_with_nothing_to_forget_does_not_rewrite_the_file(config_path):
    name_overrides.set_name(config_path, unit_id="kept", name="Still here", source_name="b")
    path = name_overrides.path_for(config_path)
    before = path.read_bytes()
    assert name_overrides.forget(config_path, []) == 0
    assert name_overrides.forget(config_path, ["other"]) == 0
    assert path.read_bytes() == before


def test_no_partial_file_is_left_behind(config_path):
    name_overrides.set_name(config_path, unit_id="abc", name="Typed", source_name="src")
    assert [p.name for p in config_path.iterdir()] == [name_overrides.FILENAME]
