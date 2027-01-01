"""One walk per pack, feeding every consumer.

These were reconcile's invariants when the walk lived there. They belong
with the module now that the runner's accept path is its second caller.
"""

import os
from pathlib import Path

from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.signatures import manifest_hash, manifest_hash_from_entries


def _tree(root: Path, files: dict[str, bytes]) -> Path:
    for relative_path, data in files.items():
        target = root / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return root


def test_the_scans_manifest_hash_is_byte_identical_to_walking_the_tree(tmp_path):
    """The one that must never drift. Two callers record a pack's
    dest_manifest_hash - the runner from a scan, and hash_source from its
    own walk of a source directory - and reconcile later compares what it
    computes against what was stored. A hasher "written the same way"
    would not be enough; both go through manifest_hash_from_entries, and
    this pins that they agree on a real tree."""
    pack = _tree(tmp_path / "pack", {
        "a.stl": b"aaa",
        "nested/b.stl": b"bb",
        "nested/deeper/c.3mf": b"cccc",
        "_img_/a.png": b"png",
    })

    assert manifest_hash_from_entries(scan_pack(pack).manifest_entries) == manifest_hash(pack)


def test_entry_names_carry_directory_names_not_just_files(tmp_path):
    """Load-bearing for resin detection: the "supported" signal is very
    often a FOLDER holding plainly-named STLs, so a files-only scan would
    silently lose it. This is why entry_names and file_exts are separate
    fields rather than one list of paths."""
    pack = _tree(tmp_path / "pack", {"Presupported/body.stl": b"x"})

    scan = scan_pack(pack)

    assert "Presupported" in scan.entry_names
    assert "body.stl" in scan.entry_names
    assert scan.file_exts == ("stl",)  # files only - a directory named foo.lys is not a resin file


def test_macos_metadata_is_kept_out_of_models_and_kept_in_the_manifest(tmp_path):
    """`._Rear Light.stl` is an AppleDouble resource fork wearing a model
    extension, so it must not become a models row - but manifest_entries
    has to keep reporting every file genuinely on disk, or this hash and
    manifest_hash's stop agreeing."""
    pack = _tree(tmp_path / "pack", {"real.stl": b"x", "._real.stl": b"y", "__MACOSX/._real.stl": b"z"})

    scan = scan_pack(pack)

    assert [row[0] for row in scan.model_rows] == ["real.stl"]
    assert sorted(entry[0] for entry in scan.manifest_entries) == [
        "._real.stl",
        "__MACOSX/._real.stl",
        "real.stl",
    ]


def test_an_unreadable_file_is_counted_not_raised(tmp_path, monkeypatch):
    """A broken symlink, or a file removed mid-walk by a concurrent run,
    must not abort the scan - the count is what makes the caller store a
    NULL manifest hash instead of one silently computed over a subset."""
    pack = _tree(tmp_path / "pack", {"good.stl": b"x", "vanishing.stl": b"y"})

    def flaky(real):
        def call(path, *args, **kwargs):
            if str(path).endswith("vanishing.stl"):
                raise OSError("stale NFS file handle")
            return real(path, *args, **kwargs)

        return call

    # Both: the walk lstats a file first (it has to know a symlink when
    # it sees one), and a stale handle fails either call.
    monkeypatch.setattr(os, "stat", flaky(os.stat))
    monkeypatch.setattr(os, "lstat", flaky(os.lstat))

    scan = scan_pack(pack)

    assert scan.unreadable_files == 1
    assert [row[0] for row in scan.model_rows] == ["good.stl"]


def test_each_file_carries_its_mtime_and_whether_it_is_a_symlink(tmp_path):
    """What the content index needs, from the same stat the walk already
    made. A symlink keeps its target's size in every older field, exactly
    as before, and says what it is here."""
    pack = _tree(tmp_path / "pack", {"real.stl": b"12345"})
    os.utime(pack / "real.stl", ns=(1_700_000_000_000_000_000, 1_700_000_000_123_456_789))
    (pack / "link.stl").symlink_to(pack / "real.stl")

    scan = scan_pack(pack)

    by_path = {f.relative_path: f for f in scan.files}
    assert by_path["real.stl"].mtime_ns == 1_700_000_000_123_456_789
    assert by_path["real.stl"].size_bytes == 5
    assert not by_path["real.stl"].is_symlink
    assert by_path["link.stl"].is_symlink
    assert by_path["link.stl"].size_bytes == 5
    assert sorted(scan.manifest_entries) == [("link.stl", 5), ("real.stl", 5)]
    assert sorted(row[0] for row in scan.model_rows) == ["link.stl", "real.stl"]


def test_relative_paths_are_posix_and_rooted_at_the_pack(tmp_path):
    # The hash is order-independent (sorted) but not separator-
    # independent, so the shape of these strings is part of the contract.
    pack = _tree(tmp_path / "pack", {"nested/deeper/c.stl": b"x"})

    assert scan_pack(pack).manifest_entries == (("nested/deeper/c.stl", 1),)


def test_an_authoring_file_is_a_model_whatever_case_its_extension_is_in(tmp_path):
    """`AUTHORING_MODEL_EXTS`: the sculpt a user opens to change the model
    counts as a model, on the same test that admitted `.scad`.

    The case half is not hypothetical padding. A real library contains
    `attachment_otter guard before pose 1.ZPR`, in a pack whose folder is
    named "Copguard editable" - upper case, because that is how ZBrush
    writes it. A rule that only matched lower case would have rescued the
    folder name's promise and none of the files.
    """
    pack = _tree(tmp_path / "pack", {
        "Dragon.blend": b"blend",
        "Sculpt.ZPR": b"zpr",
        "Rig.Fbx": b"fbx",
        "notes.txt": b"not a model",
    })

    found = {relative_path: ext for relative_path, ext, _ in scan_pack(pack).model_rows}

    assert found == {"Dragon.blend": "blend", "Sculpt.ZPR": "zpr", "Rig.Fbx": "fbx"}


def test_the_formats_left_out_stay_left_out(tmp_path):
    """Not models - see constants.py. `.mtl` is an OBJ's material list,
    `.dsf` the data a DAZ `.duf` loads, a sliced job (`.gcode`, `.ctb`,
    `.pm3m`, XYZprinting Nobel's `.3wn`) is made FROM a model, and a drawing (`.dxf`, `.slddrw`) is
    flat. A Creo part's version number is not an extension a model has.
    """
    pack = _tree(tmp_path / "pack", {
        "model.mtl": b"m", "figure.dsf": b"d", "print.gcode": b"g", "print.ctb": b"c", "print.pm3m": b"p",
        "plate.dxf": b"x", "part.slddrw": b"s", "chain01.prt.1": b"#UGC", "lich.3wn": b"3DPSNKG23WTW",
    })

    assert scan_pack(pack).model_rows == ()


def test_a_model_is_a_model_whatever_program_opens_it(tmp_path):
    """A pack holding `F16.IGS` and `F16.SLDPRT` holds models, no matter
    which program opens them. So do DAZ's `.duf` and Simplify3D's
    `.factory`."""
    names = [
        "F16.IGS", "F16.SLDPRT", "washer.x_t", "Rig.ipt", "case.f3d", "ring.3dm", "Sculpt.mb", "gun.ma",
        "scene.dae", "head.glb", "scan.ply", "car.wrl", "part.amf", "Bulbasaur.x", "Cloud.smd", "outfit.duf",
        "job.factory", "Barn Wall 4.fpp", "Torso.form", "TTM.lyt", "Harbormaster.fabbproject", "Helos.mix",
        "papercraft.pdo", "Assets.ZBP", "Mesh_7689.rip", "rigborn.mview", "Laurak_3_supported.fw3d",
        "0417_mgx_1.mgx", "Single_Use_Paddle.thing", "Vanada_Bomb_R (Supported).ags",
    ]
    pack = _tree(tmp_path / "pack", dict.fromkeys(names, b"m"))

    found = {relative_path for relative_path, _ext, _size in scan_pack(pack).model_rows}

    assert found == set(names)


def test_a_sliced_plate_in_the_container_of_a_3mf_is_no_model(tmp_path):
    """Bambu Studio writes G-code into a `.gcode.3mf`, and no triangle. The file
    stays in the manifest, as every file of the pack."""
    pack = _tree(tmp_path / "pack", {
        "Mask.3mf": b"PK", "Mask - GCODE.gcode.3mf": b"PK", "a/Mask_plate_1.GCODE.3MF": b"PK", "gcode.3mf": b"PK",
        "a.gcode.3mf/b.stl": b"solid",
    })

    scan = scan_pack(pack)

    assert sorted(row[0] for row in scan.model_rows) == ["Mask.3mf", "a.gcode.3mf/b.stl", "gcode.3mf"]
    assert len(scan.manifest_entries) == 5
