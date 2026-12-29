"""Where this tool's pictures go in a pack's `_img_`
(omnichest3d/previews_folder.py)."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnichest3d import previews_folder


@pytest.mark.parametrize(
    ("model", "previews"),
    [
        ("Dragon.stl", ("_img_/Dragon.jpg", "_img_/Dragon.png")),
        ("Parts/Deep/Arm.obj", ("Parts/Deep/_img_/Arm.jpg", "Parts/Deep/_img_/Arm.png")),
        ("Body 1.6 v2.stl", ("_img_/Body 1.6 v2.jpg", "_img_/Body 1.6 v2.png")),
    ],
    ids=["at-the-root", "in-a-folder", "a-stem-with-dots"],
)
def test_a_models_previews_are_beside_it_in_img_under_each_suffix(model, previews):
    assert previews_folder.previews_of(model) == previews
    assert previews_folder.preview_stem(model) == previews[0].rsplit(".", 1)[0]


def test_the_first_is_the_one_this_tool_writes():
    """A JPEG, so other software opens it."""
    assert previews_folder.previews_of("Dragon.stl")[0].endswith(".jpg")


def test_two_models_of_one_stem_named_by_it_have_one_preview():
    """Why one of them is named by its whole name."""
    assert previews_folder.previews_of("Cast/Dragon.stl") == previews_folder.previews_of("Cast/Dragon.lys")
    assert previews_folder.previews_of("Cast/Dragon.stl") != previews_folder.previews_of("Cast/dragon.stl")


@pytest.mark.parametrize(
    ("model", "preview"),
    [
        ("All Helos/HLT064 - Heads/TESTA2.obj", "All Helos/HLT064 - Heads/_img_/TESTA2.obj.jpg"),
        ("TESTA2.stl", "_img_/TESTA2.stl.jpg"),
        ("Body 1.6 v2.STL", "_img_/Body 1.6 v2.STL.jpg"),
    ],
    ids=["in-a-folder", "at-the-root", "a-stem-with-dots"],
)
def test_a_preview_named_by_the_whole_name_is_one_jpeg(model, preview):
    """TESTA2.obj beside TESTA2.stl each have their own. Never a `.png`."""
    assert previews_folder.previews_of(model, by_name=True) == (preview,)
    assert previews_folder.preview_stem(model, by_name=True) == preview.removesuffix(".jpg")


def test_two_models_of_one_stem_named_by_their_names_have_a_preview_each():
    assert previews_folder.previews_of("Cast/Dragon.stl", True) != previews_folder.previews_of("Cast/Dragon.lys", True)
    assert not set(previews_folder.previews_of("Cast/Dragon.stl")) & set(
        previews_folder.previews_of("Cast/Dragon.lys", True)
    )


@pytest.mark.parametrize(
    ("others", "shares"),
    [
        (["Cast/Dragon.lys"], True),
        (["Cast/Dragon.stl"], False),  # itself
        (["Cast/dragon.lys"], False),  # another stem, to Linux and to Path.stem alike
        (["Dragon.lys", "Cast/Deep/Dragon.lys"], False),  # another folder
        (["Cast/Dragon.stl.lys"], False),  # its stem is Dragon.stl
        ([], False),
    ],
    ids=["beside-it", "itself", "other-capitals", "other-folders", "a-longer-stem", "alone"],
)
def test_a_model_shares_a_stem_only_with_another_in_its_folder(others, shares):
    assert previews_folder.shares_a_stem("Cast/Dragon.stl", ["Cast/Dragon.stl", *others]) is shares


def test_an_absolute_model_gives_absolute_previews():
    """What the thumbnailer writes, from the model's own path."""
    assert previews_folder.previews_of(Path("/library/Cat/Pack/Dragon.stl"))[0] == "/library/Cat/Pack/_img_/Dragon.jpg"


@pytest.mark.parametrize(
    ("video", "poster"),
    [
        ("Turntable.mp4", "_img_/Turntable.poster.jpg"),
        ("Clips/spin.mp4", "_img_/Clips/spin.poster.jpg"),
        ("Granite Skull v1.2.webm", "_img_/Granite Skull v1.2.poster.jpg"),
    ],
    ids=["at-the-root", "in-a-folder", "a-stem-with-dots"],
)
def test_a_video_covers_poster_is_in_the_packs_img(video, poster):
    assert previews_folder.poster_of(video) == poster


@pytest.mark.parametrize(
    ("path", "tools"),
    [
        ("_img_/Dragon.jpg", True),
        ("Parts/_img_/Arm.jpg", True),
        ("_img_/box art.jpg", False),
        ("promo.jpg", False),
        ("_img_", False),
        ("Parts/my_img_/Arm.jpg", False),
    ],
    ids=["the-tools", "the-tools-in-a-folder", "the-archives", "not-in-img", "a-file-called-img", "a-folder-alike"],
)
def test_a_picture_in_img_is_the_tools_unless_the_archive_brought_it(path, tools):
    assert previews_folder.is_tool_picture(path, {"_img_/box art.jpg"}) is tools
