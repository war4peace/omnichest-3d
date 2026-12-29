"""webui/viewer.py: may this model be opened in 3D, and what does the
page say about it."""

from __future__ import annotations

from omnichest3d.config import Config
from omnichest3d.webui.viewer import ViewerState, judged_unpacked, unreadable_message, viewer_state


def _config(tmp_path, *, large: int = 100_000_000, limit: int = 250_000_000) -> Config:
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
        viewer_large_model_bytes=large,
        viewer_max_model_bytes=limit,
    )


def _model(size: int, ext: str = "stl") -> dict:
    return {"ext": ext, "size_bytes": size}


def test_a_small_stl_may_be_viewed(tmp_path):
    # GRE_28_RIFLEMAN_E.stl, in one library's biggest pack.
    state = viewer_state(_model(9_502_684), _config(tmp_path))

    assert state == ViewerState("ok")
    assert state.viewable


def test_a_large_stl_warns_with_its_size(tmp_path):
    state = viewer_state(_model(150_000_000), _config(tmp_path))

    assert state.status == "large"
    assert state.viewable
    assert state.message == "0.15 GB model. The larger a model, the longer it takes to load."


def test_exactly_the_warning_size_warns(tmp_path):
    assert viewer_state(_model(100_000_000), _config(tmp_path)).status == "large"


def test_over_the_limit_names_the_size_and_the_limit(tmp_path):
    # Scale.stl in "Game of Tyrants - Jan Snow 1_10", one library's largest.
    state = viewer_state(_model(1_844_579_034), _config(tmp_path))

    assert state.status == "too_large"
    assert not state.viewable
    assert state.message == "1.84 GB model, over this installation's 0.25 GB viewer limit"


def test_exactly_the_limit_is_still_viewable(tmp_path):
    assert viewer_state(_model(250_000_000), _config(tmp_path)).viewable


def test_the_limit_is_tested_before_the_warning(tmp_path):
    """A limit set below the warning must refuse, not warn."""
    state = viewer_state(_model(150), _config(tmp_path, large=200, limit=100))
    assert state.status == "too_large"


def test_zero_turns_each_limit_off(tmp_path):
    state = viewer_state(_model(5_000_000_000), _config(tmp_path, large=0, limit=0))
    assert state == ViewerState("ok")


def test_the_extension_is_matched_whatever_its_case(tmp_path):
    assert viewer_state(_model(1_000, ext="STL"), _config(tmp_path)).viewable


def test_a_format_without_a_mesh_route_is_unsupported(tmp_path):
    state = viewer_state(_model(1_000, ext="lys"), _config(tmp_path))

    assert state.status == "unsupported"
    assert not state.viewable
    assert state.message == "No 3D view for .lys files"


def test_the_converted_formats_are_all_viewable(tmp_path):
    for ext in ("3mf", "obj", "fbx", "blend"):
        assert viewer_state(_model(1_000, ext=ext), _config(tmp_path)).viewable


def test_a_converted_format_is_weighed_by_the_mesh_not_the_download(tmp_path):
    # 1 MB 3MF converts to ~18 MB of mesh - well under the warning.
    assert viewer_state(_model(1_000_000, ext="3mf"), _config(tmp_path)) == ViewerState("ok")


def test_a_small_file_can_still_be_too_large_once_converted(tmp_path):
    # 30 MB Blender file -> ~330 MB of mesh, over the 250 MB tab limit. The
    # message names the multiple, so a small download refused reads as sensible.
    state = viewer_state(_model(30_000_000, ext="blend"), _config(tmp_path))

    assert state.status == "too_large"
    assert state.message == (
        "0.03 GB model, about 0.33 GB of mesh at .blend's 11x, "
        "over this installation's 0.25 GB viewer limit"
    )


def test_a_large_3mf_is_judged_by_its_unpacked_size(tmp_path):
    """18 times a .3mf's size refused 124 of their 4,444, a helmet of 0.22 GB
    of mesh among them."""
    model, config = _model(59_400_000, ext="3mf"), _config(tmp_path, limit=1_000_000_000)

    assert judged_unpacked(model, config)
    assert viewer_state(model, config, unpacked=390_000_000).status == "large"
    assert viewer_state(model, config, unpacked=1_600_000_000) == ViewerState(
        "too_large",
        "0.06 GB model, about 1.04 GB of mesh once unpacked, over this installation's 1.00 GB viewer limit",
    )
    assert viewer_state(model, config, corrupted=True, unpacked=390_000_000).status == "corrupted"


def test_a_3mf_whose_unpacked_size_is_not_known_is_refused_only_when_it_cannot_fit(tmp_path):
    # As on a pack's page, which opens no file. Unpacked is never smaller.
    config = _config(tmp_path, limit=1_000_000_000)

    assert viewer_state(_model(269_000_000, ext="3mf"), config).status == "large"
    assert viewer_state(_model(1_600_000_000, ext="3mf"), config) == ViewerState(
        "too_large",
        "1.60 GB model, at least 1.04 GB of mesh once unpacked, over this installation's 1.00 GB viewer limit",
    )


def test_only_a_3mf_the_estimate_puts_over_the_limit_is_judged_unpacked(tmp_path):
    config = _config(tmp_path, limit=1_000_000_000)

    assert not judged_unpacked(_model(55_000_000, ext="3mf"), config)
    assert not judged_unpacked(_model(5_000_000_000), config)
    assert not judged_unpacked(_model(5_000_000_000, ext="blend"), config)
    assert not judged_unpacked(_model(5_000_000_000, ext="3mf"), _config(tmp_path, limit=0))


def test_a_converted_format_can_land_in_the_warning_band(tmp_path):
    # 8 MB 3MF -> ~144 MB of mesh, past the 100 MB warning, under the limit.
    state = viewer_state(_model(8_000_000, ext="3mf"), _config(tmp_path))

    assert state.status == "large"
    assert state.message == "0.01 GB model. The larger a model, the longer it takes to load."


# --- a corrupted model ---


def test_a_corrupted_model_has_no_3d_view_whatever_its_size(tmp_path):
    """Its sound part showed a model marked corrupted as sound. No size
    makes it viewable, so the verdict comes before the limits."""
    for size in (1_000, 150_000_000, 1_844_579_034):
        state = viewer_state(_model(size), _config(tmp_path), corrupted=True)

        assert state == ViewerState("corrupted", "This file is corrupted, so it has no 3D view.")
        assert not state.viewable


def test_a_format_with_no_3d_view_is_still_named_for_its_format(tmp_path):
    assert viewer_state(_model(1_000, ext="lys"), _config(tmp_path), corrupted=True).status == "unsupported"


# --- a file its reader could not read ---

_FILE = "/srv/Models/Cat/My Pack/j.glb"


def test_the_reason_names_the_file_not_its_folders_and_no_class():
    """The view showed `ValueError: AssimpError: ...`, and for five
    formats the readers' text named the file by its whole path."""
    said = unreadable_message(
        "glb",
        f'ValueError: AssimpError: No suitable reader found for the file format of file "{_FILE}".',
        (_FILE,),
    )

    assert said == 'This .glb file could not be read. No suitable reader found for the file format of file "j.glb".'


def test_each_readers_text_is_said_plainly():
    for text, reason in (
        ("ValueError: AssimpError: StreamReader: File is empty or EOF is already reached",
         "File is empty or EOF is already reached."),
        ("BadZipFile: File is not a zip file", "File is not a zip file."),
        ("JSONDecodeError: Expecting value: line 1 column 1 (char 0)", "Expecting value: line 1 column 1 (char 0)."),
        ("HoldsNoMesh: the Simplify3D project holds no model", "The Simplify3D project holds no model."),
        # A reader's own prefix says which reader spoke, and stays.
        ("ValueError: ufbx: Empty file; assimp: AssimpError: FBX-Parser unexpected end of file",
         "ufbx: Empty file; assimp: FBX-Parser unexpected end of file."),
        ("ValueError: AssimpError: GLTF: No JSON file contents", "GLTF: No JSON file contents."),
        # A file's name is never capitalised; a path of another file loses its folders.
        (f"ValueError: AssimpError: {_FILE} is too small.", "j.glb is too small."),
        ("ValueError: AssimpError: File /tmp/stl_tmp/1a2b/inner.ply is empty.", "File inner.ply is empty."),
        # A name in two humps ending the reason is a word of it, not a class.
        ("ValueError: AssimpError: Header mismatch, file is not an XFile", "Header mismatch, file is not an XFile."),
    ):
        assert unreadable_message("glb", text, (_FILE,)) == f"This .glb file could not be read. {reason}"


def test_a_class_alone_says_only_that_the_file_could_not_be_read():
    assert unreadable_message("ply", "MemoryError", (_FILE,)) == "This .ply file could not be read."


def test_a_long_reason_is_cut_after_the_path_is_gone():
    said = unreadable_message("glb", f"ValueError: {_FILE} " + "x" * 400, (_FILE,))
    assert said.startswith("This .glb file could not be read. j.glb xxx") and said.endswith("xxx...")
    assert len(said) == len("This .glb file could not be read. ") + 200 and "/srv" not in said
