"""The pre-check's choice files under saves that arrive together
(planning/choice_files.py). Pressing Enter in a name box posts it twice
at once, and the second save's rename must not find its temporary file
already moved - a 500."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from omnichest3d.planning import (
    cover_choices,
    delete_choices,
    name_overrides,
    overlap_choices,
    pack_categories,
    pack_sets,
    pack_tags,
)

SAVES = [
    lambda cfg, i: name_overrides.set_name(cfg, unit_id=f"u{i}", name=f"Name {i}", source_name=f"s{i}"),
    lambda cfg, i: pack_sets.set_for(cfg, unit_id=f"u{i}", name=f"Set {i % 3}", source_name=f"s{i}"),
    lambda cfg, i: pack_tags.add(cfg, unit_id=f"u{i}", name=f"tag{i}", source_name=f"s{i}"),
    lambda cfg, i: pack_categories.set_for(cfg, unit_id=f"u{i}", category=f"Cat {i}", source_name=f"s{i}"),
    lambda cfg, i: overlap_choices.set_choice(
        cfg, unit_id=f"u{i}", choice="add", pack_id=i, pack_name="P", source_name=f"s{i}"
    ),
    lambda cfg, i: cover_choices.set_for(
        cfg, unit_id=f"u{i}", target_unit_id=f"t{i}", source_name=f"s{i}.jpg", target_name=f"T{i}"
    ),
    lambda cfg, i: delete_choices.approve(cfg, unit_id=f"u{i}", pack_id=i, pack_name="P", source_name=f"s{i}"),
]
LOADS = [
    name_overrides.load,
    pack_sets.load,
    pack_tags.load,
    pack_categories.load,
    overlap_choices.load,
    cover_choices.load,
    delete_choices.load,
]


@pytest.mark.parametrize("which", range(len(SAVES)))
def test_saves_arriving_together_all_land(tmp_path, which):
    with ThreadPoolExecutor(16) as pool:
        list(pool.map(lambda i: SAVES[which](tmp_path, i), range(120)))

    assert len(LOADS[which](tmp_path)) == 120  # none lost
    assert not list(tmp_path.glob("*.partial"))


def test_one_box_saved_twice_at_once_is_not_an_error(tmp_path):
    """Enter fires `change` and `submit` together."""
    with ThreadPoolExecutor(8) as pool:
        list(
            pool.map(
                lambda _: name_overrides.set_name(tmp_path, unit_id="u", name="Dragon", source_name="s"), range(64)
            )
        )

    assert name_overrides.load(tmp_path) == {"u": "Dragon"}


def test_a_deletion_approval_naming_no_pack_is_dropped(tmp_path):
    """A deletion is the last thing to apply on a guess (planning/delete_choices.py)."""
    import json

    delete_choices.path_for(tmp_path).write_text(
        json.dumps({"version": 1, "approved": [{"unit_id": "u1", "pack_id": "7"}, {"unit_id": "u2", "pack_id": 7}]})
    )

    assert delete_choices.load(tmp_path) == {"u2": 7}
