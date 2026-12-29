"""The store behind the pre-check's editable Pack set column
(omnichest3d/planning/pack_sets.py)."""

import json
from pathlib import Path

import pytest

from omnichest3d.planning import pack_sets


@pytest.fixture
def config_path(tmp_path):
    d = tmp_path / "config"
    d.mkdir()
    return d


def test_a_set_survives_a_round_trip(config_path):
    pack_sets.set_for(
        config_path, unit_id="abc123", name="Skellion", source_name="Skellion Bust.zip"
    )
    assert pack_sets.load(config_path) == {"abc123": "Skellion"}


def test_two_units_with_the_same_name_are_one_set(config_path):
    pack_sets.set_for(config_path, unit_id="a", name="Skellion", source_name="Bust")
    pack_sets.set_for(config_path, unit_id="b", name="Skellion", source_name="Renders")
    pack_sets.set_for(config_path, unit_id="c", name="Other", source_name="Elsewhere")
    assert pack_sets.members(config_path) == {"Skellion": ["a", "b"], "Other": ["c"]}


def test_setting_the_same_unit_twice_moves_it_rather_than_appending(config_path):
    pack_sets.set_for(config_path, unit_id="a", name="First", source_name="src")
    pack_sets.set_for(config_path, unit_id="a", name="Second", source_name="src")
    assert pack_sets.load(config_path) == {"a": "Second"}
    stored = json.loads(pack_sets.path_for(config_path).read_text())
    assert len(stored["sets"]) == 1


def test_the_file_records_the_source_name_for_a_human_reading_it(config_path):
    pack_sets.set_for(config_path, unit_id="a", name="Skellion", source_name="Skellion Renders.rar")
    stored = json.loads(pack_sets.path_for(config_path).read_text())
    entry = stored["sets"][0]
    assert entry["source_name"] == "Skellion Renders.rar"
    assert entry["set_at"]
    assert stored["version"] == pack_sets.VERSION


def test_a_name_is_cleaned_on_the_way_in(config_path):
    returned = pack_sets.set_for(config_path, unit_id="a", name="  Skellion  ", source_name="src")
    assert returned == "Skellion"
    assert pack_sets.load(config_path) == {"a": "Skellion"}


@pytest.mark.parametrize("bad", ["", "   ", ".", "..", "a/b", ".hidden", "_img_", "x" * 300])
def test_an_illegal_name_is_refused(config_path, bad):
    # A set name becomes a pack folder directly - the run hands it to
    # plan_merge as folder_name - so it is held to exactly the rules a
    # rename and a merge are.
    with pytest.raises(pack_sets.SetNameRefused):
        pack_sets.set_for(config_path, unit_id="a", name=bad, source_name="src")


def test_an_illegal_name_hand_edited_into_the_file_is_dropped_on_load(config_path):
    pack_sets.path_for(config_path).write_text(
        json.dumps(
            {
                "version": 1,
                "sets": [
                    {"unit_id": "good", "set_name": "Skellion", "source_name": "x"},
                    {"unit_id": "bad", "set_name": "../../etc", "source_name": "y"},
                ],
            }
        )
    )
    assert pack_sets.load(config_path) == {"good": "Skellion"}


def test_an_unreadable_file_costs_the_sets_in_it_and_nothing_else(config_path):
    pack_sets.path_for(config_path).write_text("{ this is not json")
    assert pack_sets.load(config_path) == {}
    assert pack_sets.members(config_path) == {}


def test_no_file_at_all_is_not_an_error(config_path):
    assert pack_sets.load(config_path) == {}
    assert pack_sets.members(config_path) == {}
    assert pack_sets.clear(config_path, "nobody") is False
    assert pack_sets.forget(config_path, ["nobody"]) == 0
    assert pack_sets.rename(config_path, "nothing", "Something") == 0


def test_clear_takes_a_unit_out_of_its_set(config_path):
    pack_sets.set_for(config_path, unit_id="a", name="Skellion", source_name="src")
    assert pack_sets.clear(config_path, "a") is True
    assert pack_sets.load(config_path) == {}
    assert pack_sets.clear(config_path, "a") is False


def test_forget_drops_only_the_units_it_is_given(config_path):
    pack_sets.set_for(config_path, unit_id="spent", name="Skellion", source_name="a")
    pack_sets.set_for(config_path, unit_id="kept", name="Skellion", source_name="b")
    assert pack_sets.forget(config_path, ["spent", "never-existed"]) == 1
    assert pack_sets.load(config_path) == {"kept": "Skellion"}


def test_forget_with_nothing_to_forget_does_not_rewrite_the_file(config_path):
    pack_sets.set_for(config_path, unit_id="kept", name="Skellion", source_name="b")
    path = pack_sets.path_for(config_path)
    before = path.read_bytes()
    assert pack_sets.forget(config_path, []) == 0
    assert pack_sets.forget(config_path, ["other"]) == 0
    assert path.read_bytes() == before


def test_rename_moves_every_member_at_once(config_path):
    for unit_id, source in (("a", "Bust"), ("b", "Renders"), ("c", "Supports")):
        pack_sets.set_for(config_path, unit_id=unit_id, name="Skelator", source_name=source)
    pack_sets.set_for(config_path, unit_id="d", name="Elsewhere", source_name="other")
    assert pack_sets.rename(config_path, "Skelator", "Skellion") == 3
    assert pack_sets.members(config_path) == {"Skellion": ["a", "b", "c"], "Elsewhere": ["d"]}


def test_rename_onto_an_existing_name_joins_the_two_sets(config_path):
    # The obvious way to correct a set split by a typo, so it is allowed
    # rather than refused.
    pack_sets.set_for(config_path, unit_id="a", name="Skellion", source_name="Bust")
    pack_sets.set_for(config_path, unit_id="b", name="Skelator", source_name="Renders")
    assert pack_sets.rename(config_path, "Skelator", "Skellion") == 1
    assert pack_sets.members(config_path) == {"Skellion": ["a", "b"]}


def test_rename_refuses_an_illegal_name_before_touching_anything(config_path):
    pack_sets.set_for(config_path, unit_id="a", name="Skellion", source_name="Bust")
    with pytest.raises(pack_sets.SetNameRefused):
        pack_sets.rename(config_path, "Skellion", "../..")
    assert pack_sets.load(config_path) == {"a": "Skellion"}


def test_rename_of_a_set_that_is_not_there_changes_nothing(config_path):
    pack_sets.set_for(config_path, unit_id="a", name="Skellion", source_name="Bust")
    path = pack_sets.path_for(config_path)
    before = path.read_bytes()
    assert pack_sets.rename(config_path, "Nobody", "Somebody") == 0
    assert path.read_bytes() == before


def test_no_partial_file_is_left_behind(config_path):
    pack_sets.set_for(config_path, unit_id="a", name="Skellion", source_name="src")
    assert [p.name for p in config_path.iterdir()] == [pack_sets.FILENAME]


# --- letter case -----------------------------


def test_a_name_typed_in_other_letter_case_joins_the_set_already_there(config_path):
    """"Not From Mars Alien" on the archive's row, "Not From mars Alien"
    on the model's: they must not be two sets of one, each held for want
    of a second archive. On a share Windows reads they are one folder, so
    they are one set, spelled as it was first typed."""
    pack_sets.set_for(config_path, unit_id="a", name="Not From Mars Alien", source_name="RTG")
    assert (
        pack_sets.set_for(config_path, unit_id="b", name="Not From mars Alien", source_name="Street Food")
        == "Not From Mars Alien"
    )
    assert pack_sets.members(config_path) == {"Not From Mars Alien": ["a", "b"]}
    stored = json.loads(pack_sets.path_for(config_path).read_text(encoding="utf-8"))
    assert {entry["set_name"] for entry in stored["sets"]} == {"Not From Mars Alien"}


def test_a_set_already_split_by_letter_case_is_read_as_one(config_path):
    """A file an old version wrote: read as one set under the spelling
    typed first, and written so too."""
    pack_sets.path_for(config_path).write_text(
        json.dumps(
            {
                "version": 1,
                "sets": [
                    {"unit_id": "a", "set_name": "Not From Mars Alien", "source_name": "RTG",
                     "set_at": "2026-11-26T21:53:29.077886+00:00"},
                    {"unit_id": "b", "set_name": "Not From mars Alien", "source_name": "Street Food",
                     "set_at": "2026-11-26T21:53:33.926806+00:00"},
                ],
                "categories": [{"set_name": "Not From mars Alien", "category": "Sci-Fi"}],
            }
        ),
        encoding="utf-8",
    )
    assert pack_sets.load(config_path) == {"a": "Not From Mars Alien", "b": "Not From Mars Alien"}
    # A choice made under the other spelling is the set's.
    assert pack_sets.categories(config_path) == {"Not From Mars Alien": "Sci-Fi"}
    pack_sets.set_for(config_path, unit_id="c", name="Elsewhere", source_name="other")
    stored = json.loads(pack_sets.path_for(config_path).read_text(encoding="utf-8"))
    assert [entry["set_name"] for entry in stored["sets"]] == [
        "Elsewhere",
        "Not From Mars Alien",
        "Not From Mars Alien",
    ]
    assert stored["categories"] == [{"set_name": "Not From Mars Alien", "category": "Sci-Fi"}]


def test_a_choice_made_again_in_other_letter_case_replaces_the_first(config_path):
    _thunderheads(config_path)
    pack_sets.set_category(config_path, name="Thunderheads", category="Marvel")
    pack_sets.set_category(config_path, name="THUNDERHEADS", category="Comics")
    assert pack_sets.categories(config_path) == {"Thunderheads": "Comics"}


def test_a_set_renamed_to_its_own_name_in_other_letter_case_takes_it(config_path):
    pack_sets.set_for(config_path, unit_id="a", name="not from mars alien", source_name="RTG")
    pack_sets.set_for(config_path, unit_id="b", name="Not From Mars Alien", source_name="Street Food")
    pack_sets.set_category(config_path, name="not from mars alien", category="Sci-Fi")
    assert pack_sets.rename(config_path, "not from mars alien", "Not From Mars Alien") == 2
    assert pack_sets.members(config_path) == {"Not From Mars Alien": ["a", "b"]}
    assert pack_sets.categories(config_path) == {"Not From Mars Alien": "Sci-Fi"}


def test_a_set_renamed_onto_another_in_other_letter_case_joins_it_under_its_spelling(config_path):
    pack_sets.set_for(config_path, unit_id="a", name="Skellion", source_name="Bust")
    pack_sets.set_for(config_path, unit_id="b", name="Skelator", source_name="Renders")
    assert pack_sets.rename(config_path, "Skelator", "SKELLION") == 1
    assert pack_sets.members(config_path) == {"Skellion": ["a", "b"]}


# --- what may be in a set at all -------------------------------------


def _unit(kind, *names):
    from omnichest3d.discovery.models import IntakeKind, IntakeUnit, SourceFile

    sources = tuple(
        SourceFile(path=Path("/stl_dl") / n, name=n, ext=n.rsplit(".", 1)[-1].lower(), size_bytes=1)
        for n in names
    )
    return IntakeUnit(kind=getattr(IntakeKind, kind), display_name=names[0], sources=sources)


def test_anything_that_becomes_a_pack_can_be_in_a_set():
    for kind in ("SINGLE_ARCHIVE", "MULTIPART_ARCHIVE_GROUP", "LOOSE_FILE_GROUP", "LOOSE_DIRECTORY"):
        assert pack_sets.member_role(_unit(kind, "Skellion.zip")) == pack_sets.MEMBER_ARCHIVE


def test_only_model_files_that_came_without_an_archive_go_in_the_pack_itself():
    """A loose file group's files go at the root of the set's pack; an
    archive, its volumes and a folder keep a folder of their own."""
    assert pack_sets.at_the_root(_unit("LOOSE_FILE_GROUP", "Not+From+Mars+RTG.3mf"))
    for kind in ("SINGLE_ARCHIVE", "MULTIPART_ARCHIVE_GROUP", "LOOSE_DIRECTORY", "ORPHAN"):
        assert not pack_sets.at_the_root(_unit(kind, "Skellion.zip"))


def test_a_loose_cover_image_or_video_can_be_in_a_set():
    """The whole point: an image belonging to a pack made of several
    archives is named after none of them, so the pairing cannot place it
    and the operator has to."""
    for name in ("cover.jpg", "cover.PNG", "turntable.mp4"):
        assert pack_sets.member_role(_unit("ORPHAN", name)) == pack_sets.MEMBER_COVER


def test_anything_else_loose_can_be_in_no_set():
    """It could never become a pack and could never become a cover, so a
    set holding one is held forever."""
    for name in ("notes.log", "readme.txt", "Pack.zip.crdownload"):
        assert pack_sets.member_role(_unit("ORPHAN", name)) is None


# --- a set's own category --


def _thunderheads(config_path, *unit_ids):
    for unit_id in unit_ids or ("a", "b"):
        pack_sets.set_for(config_path, unit_id=unit_id, name="Thunderheads", source_name=unit_id)


def test_a_set_s_category_survives_a_round_trip(config_path):
    _thunderheads(config_path)
    assert pack_sets.set_category(config_path, name="Thunderheads", category=" Marvel ") == "Marvel"
    assert pack_sets.categories(config_path) == {"Thunderheads": "Marvel"}
    # Beside the members, not instead of them.
    assert pack_sets.members(config_path) == {"Thunderheads": ["a", "b"]}


@pytest.mark.parametrize("default", ["", "   ", "_UNSORTED", "_unsorted"])
def test_choosing_the_default_takes_a_set_s_category_back(config_path, default):
    _thunderheads(config_path)
    pack_sets.set_category(config_path, name="Thunderheads", category="Marvel")
    assert pack_sets.set_category(config_path, name="Thunderheads", category=default) == "_UNSORTED"
    assert pack_sets.categories(config_path) == {}
    assert "categories" not in json.loads(pack_sets.path_for(config_path).read_text())


@pytest.mark.parametrize("bad", ["a/b", "..", ".hidden", "_img_", "x" * 300])
def test_an_illegal_category_is_refused_and_nothing_is_stored(config_path, bad):
    from omnichest3d.planning import pack_categories

    _thunderheads(config_path)
    with pytest.raises(pack_categories.CategoryRefused):
        pack_sets.set_category(config_path, name="Thunderheads", category=bad)
    assert pack_sets.categories(config_path) == {}


def test_an_illegal_category_hand_edited_into_the_file_is_dropped_on_load(config_path):
    """It becomes the folder above the pack, so the file is one edit away
    from a path that leaves the share - read back through the same rule."""
    pack_sets.path_for(config_path).write_text(
        json.dumps(
            {
                "version": 1,
                "sets": [
                    {"unit_id": "a", "set_name": "Good", "source_name": "x"},
                    {"unit_id": "b", "set_name": "Bad", "source_name": "y"},
                ],
                "categories": [
                    {"set_name": "Good", "category": "Marvel"},
                    {"set_name": "Bad", "category": "../../etc"},
                ],
            }
        )
    )
    assert pack_sets.categories(config_path) == {"Good": "Marvel"}


def test_a_set_s_category_goes_with_it_when_it_is_renamed(config_path):
    _thunderheads(config_path)
    pack_sets.set_category(config_path, name="Thunderheads", category="Marvel")
    pack_sets.rename(config_path, "Thunderheads", "Thunderheads Heroes")
    assert pack_sets.categories(config_path) == {"Thunderheads Heroes": "Marvel"}


def test_renamed_onto_a_set_that_has_a_category_the_target_s_stays(config_path):
    """The set being joined is the one the operator filed while looking at it."""
    _thunderheads(config_path)
    pack_sets.set_for(config_path, unit_id="c", name="Thunderhead", source_name="c")
    pack_sets.set_category(config_path, name="Thunderheads", category="Marvel")
    pack_sets.set_category(config_path, name="Thunderhead", category="Heroes")
    pack_sets.rename(config_path, "Thunderhead", "Thunderheads")
    assert pack_sets.categories(config_path) == {"Thunderheads": "Marvel"}
    assert pack_sets.members(config_path) == {"Thunderheads": ["a", "b", "c"]}


def test_renamed_onto_a_set_without_one_the_renamed_set_brings_its_own(config_path):
    _thunderheads(config_path)
    pack_sets.set_for(config_path, unit_id="c", name="Thunderhead", source_name="c")
    pack_sets.set_category(config_path, name="Thunderhead", category="Heroes")
    pack_sets.rename(config_path, "Thunderhead", "Thunderheads")
    assert pack_sets.categories(config_path) == {"Thunderheads": "Heroes"}


def test_editing_the_members_keeps_the_set_s_category(config_path):
    _thunderheads(config_path)
    pack_sets.set_category(config_path, name="Thunderheads", category="Marvel")
    pack_sets.set_for(config_path, unit_id="c", name="Thunderheads", source_name="c")
    pack_sets.clear(config_path, "a")
    assert pack_sets.forget(config_path, ["b"]) == 1
    assert pack_sets.categories(config_path) == {"Thunderheads": "Marvel"}


def test_a_set_s_category_is_forgotten_with_its_last_member(config_path):
    """How the run forgets it: its members are forgotten once processed,
    and a category nobody is in would otherwise be picked up by the next
    set that happens to reuse the name."""
    _thunderheads(config_path)
    pack_sets.set_category(config_path, name="Thunderheads", category="Marvel")
    pack_sets.forget(config_path, ["a", "b"])
    assert pack_sets.categories(config_path) == {}
    assert "categories" not in json.loads(pack_sets.path_for(config_path).read_text())


def test_a_category_for_a_set_nobody_is_in_is_not_kept(config_path):
    assert pack_sets.set_category(config_path, name="Nobody", category="Marvel") == "Marvel"
    assert pack_sets.categories(config_path) == {}


def test_the_report_merges_at_exactly_the_minimum():
    """PackSetPlan.merges writes MIN_MEMBERS out as a literal (the report
    package cannot import the planning one); this keeps the two equal."""
    from omnichest3d.report.models import PackSetPlan

    def plan(archives):
        return PackSetPlan(name="x", member_unit_ids=[], ready=True, archive_count=archives)

    assert plan(pack_sets.MIN_MEMBERS).merges
    assert not plan(pack_sets.MIN_MEMBERS - 1).merges
