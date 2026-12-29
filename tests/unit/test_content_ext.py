"""What the content index records of what each file's bytes are (schema
56, `pack_files.content_ext`).

19,547 of one library's `.stl` models are PNG pictures, and the index
had read every one of them whole to hash it, and said nothing. It
records now, from the first bytes of the read it makes anyway, the
extension a file's bytes call for when they contradict its name - `png`
for a PNG named `.stl`, `zip` for a zip named `.url` - and `''` when
they do not; NULL until a pass has read the file since schema 56."""

from __future__ import annotations

import io
import os
import struct
import zipfile

import pytest
from PIL import Image

from tests.unit.test_content_index import _pack, _rows, _touch_later, config, conn  # noqa: F401 - fixtures
from omnichest3d import library_db
from omnichest3d.execution import content_index
from omnichest3d.library_db import schema


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 40, 40)).save(buffer, format="PNG")
    return buffer.getvalue()


def _zip(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buffer.getvalue()


def _stl(triangles: int = 2) -> bytes:
    return b"exported".ljust(80, b"\0") + struct.pack("<I", triangles) + bytes(range(50)) * triangles


FILES = {
    "model.stl": _stl(),
    "images/card_preview_model.stl": _png(),
    "Deluxe Moon Bauble.url": _zip({"Badger yellow parts.stl": _stl(1)}),
    "print.3mf": _zip({"3D/3dmodel.model": b"<model/>"}),
    "bundle.stl": _zip({"a.stl": _stl(1)}),
    "notes.txt": b"print at 0.05 mm",
    "cover.png": _png(),
}


def _exts(conn, pack_id) -> dict[str, str | None]:  # noqa: F811
    return {path: row.content_ext for path, row in _rows(conn, pack_id).items()}


def test_a_pass_records_what_each_files_bytes_call_for(conn, config):  # noqa: F811
    pack_id, dest = _pack(conn, config, "Bauble", FILES)

    content_index.index_pack(conn, pack_id, dest)

    assert _exts(conn, pack_id) == {
        "model.stl": "",
        "images/card_preview_model.stl": "png",
        "Deluxe Moon Bauble.url": "zip",
        # A zip is a 3MF's own format.
        "print.3mf": "",
        "bundle.stl": "zip",
        "notes.txt": "",
        "cover.png": "",
    }


def test_the_record_costs_no_read_of_its_own(conn, config, monkeypatch):  # noqa: F811
    pack_id, dest = _pack(conn, config, "Bauble", {"images/card.stl": _png(), "model.stl": _stl()})
    opened: list[str] = []
    real_open = open

    def counting_open(path, *args, **kwargs):
        opened.append(os.path.basename(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", counting_open)
    content_index.index_pack(conn, pack_id, dest)

    assert sorted(opened) == ["card.stl", "model.stl"]


def test_a_file_changed_and_read_again_gets_its_new_value(conn, config):  # noqa: F811
    pack_id, dest = _pack(conn, config, "Bauble", {"images/card.stl": _png()})
    content_index.index_pack(conn, pack_id, dest)
    _touch_later(dest / "images/card.stl", _stl())

    content_index.index_pack(conn, pack_id, dest)

    assert _exts(conn, pack_id) == {"images/card.stl": ""}


def test_a_file_added_after_the_pass_is_recorded_too(conn, config):  # noqa: F811
    pack_id, dest = _pack(conn, config, "Bauble", {"model.stl": _stl()})
    content_index.index_pack(conn, pack_id, dest)
    (dest / "cover.stl").write_bytes(_png())

    content_index.index_new_files(conn, pack_id, dest, ["cover.stl"])

    assert _exts(conn, pack_id)["cover.stl"] == "png"


def test_a_rename_keeps_the_value_and_a_new_extension_makes_it_unknown(conn, config):  # noqa: F811
    pack_id, dest = _pack(conn, config, "Bauble", {"images/card.stl": _png(), "images/two.stl": _png()})
    content_index.index_pack(conn, pack_id, dest)

    library_db.rename_in_pack(conn, pack_id, "images", "pictures")
    library_db.rename_in_pack(conn, pack_id, "pictures/two.stl", "pictures/two.png")

    assert _exts(conn, pack_id) == {"pictures/card.stl": "png", "pictures/two.png": None}


def test_a_file_moved_inside_its_pack_keeps_its_value(conn, config):  # noqa: F811
    pack_id, dest = _pack(conn, config, "Bauble", {"images/card.stl": _png()})
    content_index.index_pack(conn, pack_id, dest)
    (dest / "elsewhere").mkdir()
    os.rename(dest / "images/card.stl", dest / "elsewhere/card.stl")

    result = content_index.index_pack(conn, pack_id, dest)

    assert result.moved == 1 and result.hashed == 0
    assert _exts(conn, pack_id) == {"elsewhere/card.stl": "png"}


def test_hash_file_still_answers_in_three(tmp_path):
    path = tmp_path / "a.stl"
    path.write_bytes(_stl())

    crc, digest, read = content_index.hash_file(path)

    assert read == len(_stl()) and content_index.hash_file(path).head == _stl()[:4096]


def test_schema_56_leaves_every_row_there_is_unread(conn, config):  # noqa: F811
    pack_id, dest = _pack(conn, config, "Bauble", {"images/card.stl": _png()})
    content_index.index_pack(conn, pack_id, dest)
    with conn:
        conn.execute("DROP INDEX idx_pack_files_wrong_ext")
        conn.execute("DROP INDEX idx_pack_files_unread_ext")
        conn.execute("ALTER TABLE pack_files DROP COLUMN content_ext")
        conn.execute("PRAGMA user_version = 55")

    schema.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == schema._SCHEMA_VERSION >= 56
    assert _exts(conn, pack_id) == {"images/card.stl": None}
    indexes = {row[1] for row in conn.execute("PRAGMA index_list(pack_files)")}
    assert {"idx_pack_files_wrong_ext", "idx_pack_files_unread_ext"} <= indexes


def test_schema_69_asks_every_file_whose_format_the_rule_now_asks_again(conn, config):  # noqa: F811
    """A file is asked its format, not only its kind, but for a picture.
    What the rule of an old version answered of a model, a print file, a
    video, an archive and a web shortcut is read again; a picture's, a
    text's and a PDF's answers stay, as the rule asks them nothing new.
    Schema 70, after it, asks again every answer that named nothing, so
    only the answers that named an extension tell the two apart."""
    pack_id, dest = _pack(
        conn,
        config,
        "Frostcraft",
        {
            "Shrike2.3mf": _stl(),
            "images/card.stl": _png(),
            "box.png": _stl(),
            "guide.pdf": _stl(),
        },
    )
    content_index.index_pack(conn, pack_id, dest)
    assert _exts(conn, pack_id) == {
        "Shrike2.3mf": "stl",
        "images/card.stl": "png",
        "box.png": "stl",
        "guide.pdf": "stl",
    }
    with conn:
        conn.execute("PRAGMA user_version = 68")

    schema.initialize_schema(conn)

    assert _exts(conn, pack_id) == {"Shrike2.3mf": None, "images/card.stl": None, "box.png": "stl", "guide.pdf": "stl"}
    # Once: what the look records afterwards stays.
    with conn:
        conn.execute("UPDATE pack_files SET content_ext = 'stl' WHERE relative_path = 'Shrike2.3mf'")
    schema.initialize_schema(conn)
    assert _exts(conn, pack_id)["Shrike2.3mf"] == "stl"


def test_schema_70_asks_every_file_the_rule_said_nothing_of_again(conn, config):  # noqa: F811
    """The rule tells seven more model formats, so what it read as nothing
    to say may be one: `Ki-Adi-Mundi1.2_fixed.stl` is an OBJ. An answer
    that named an extension stays, and a file whose extension the rule
    does not know is not asked."""
    pack_id, dest = _pack(
        conn,
        config,
        "Star Wars",
        {
            "Ki-Adi-Mundi1.2_fixed.stl": b"# File exported by ZBrush\nv 1 2 3\nv 4 5 6\nv 7 8 9\nf 1 2 3\n",
            "images/card.stl": _png(),
            "cover.png": _png(),
            "notes.txt": b"print at 0.05 mm",
            "model.dat": b"anything",
        },
    )
    content_index.index_pack(conn, pack_id, dest)
    with conn:
        # As an old version's rule left it: an OBJ was nothing it could name.
        conn.execute("UPDATE pack_files SET content_ext = '' WHERE relative_path = 'Ki-Adi-Mundi1.2_fixed.stl'")
        conn.execute("PRAGMA user_version = 69")

    schema.initialize_schema(conn)

    assert _exts(conn, pack_id) == {
        "Ki-Adi-Mundi1.2_fixed.stl": None,
        "images/card.stl": "png",
        "cover.png": None,
        "notes.txt": None,
        "model.dat": "",
    }


def test_schema_57_asks_every_answer_of_the_narrower_rule_again(conn, config):  # noqa: F811
    pack_id, dest = _pack(conn, config, "Bauble", {"images/card.stl": _png(), "model.stl": _stl()})
    content_index.index_pack(conn, pack_id, dest)
    with conn:
        conn.execute("PRAGMA user_version = 56")

    schema.initialize_schema(conn)

    assert _exts(conn, pack_id) == {"images/card.stl": None, "model.stl": None}
    # Once: answers recorded since stay.
    content_index.index_pack(conn, pack_id, dest, scan=None)
    with conn:
        conn.execute("UPDATE pack_files SET content_ext = 'png' WHERE relative_path = 'images/card.stl'")
    schema.initialize_schema(conn)
    assert _exts(conn, pack_id)["images/card.stl"] == "png"


_LYCHEE = b"\x04\x00\x00\x00" + b'{"mangoFiles": []}'.ljust(120, b" ")
_GCODE = b"; generated by PrusaSlicer 2.9.6\nG1 X0 Y0\n"
# Seven model formats told by their own bytes.
_OBJ = (
    b"# File exported by ZBrush version 2019\r\n# www.zbrush.com\r\n#Vertex Count 283789\r\n"
    b"mtllib Ki-Adi-Mundi.mtl\r\nusemtl defaultMat\r\nv -0.5 1.25 3e-2\r\nv 0.5 1.25 0.03\r\n"
    b"v 0 2 0.03\r\nvt 0.1 0.2\r\nf 1/1 2/1 3/1\r\n"
)
_FBX = b"Kaydara FBX Binary  \x00\x1a\x00\xe8\x1c\x00\x00" + b"\0" * 60
_FBX_TEXT = b"; FBX 7.3.0 project file\n; Copyright (C) 1997-2010 Autodesk Inc.\n\nFBXHeaderExtension:  {\n"
_GLB = b"glTF" + struct.pack("<II", 2, 92) + b"\0" * 80
_PLY = b"ply\nformat binary_little_endian 1.0\nelement vertex 8\nproperty float x\n"
_STEP = b"ISO-10303-21;\nHEADER;\nFILE_DESCRIPTION(('FreeCAD Model'),'2;1');\n"
_DAE = b'<?xml version="1.0" encoding="utf-8"?>\n<COLLADA xmlns="http://www.collada.org/2005/11/COLLADASchema">\n'
_VRML = b"#VRML V2.0 utf8\nShape { geometry IndexedFaceSet { } }\n"


@pytest.mark.parametrize(
    ("name", "data", "expected"),
    [
        ("a.stl", _stl(), ""),
        ("a.stl", _png(), "png"),
        ("a.url", _zip({"x.stl": _stl(1)}), "zip"),
        ("a.url", _zip({"3D/3dmodel.model": b"<model/>"}), "3mf"),
        ("a.lys", _zip({"scene.bin": b"x"}), ""),
        ("a.png", b"\xff\xd8\xff\xe0" + b"\0" * 60, ""),  # a picture under another picture's name
        ("a.docx", _zip({"word/document.xml": b"<w/>"}), ""),
        # Another format of the same kind: renamed, but for a format with
        # more than one name, and a zip under a format that is one.
        ("Shrike2.3mf", _stl(), "stl"),
        ("a.obj", _stl(), "stl"),
        ("a.stl", _zip({"3D/3dmodel.model": b"<model/>"}), "3mf"),
        ("a.stl", b"BLENDER-v300" + b"\0" * 60, "blend"),
        ("a.3mf", _LYCHEE, "lys"),
        ("a.lyt", _LYCHEE, ""),
        ("a.lys", _zip({"3D/3dmodel.model": b"<model/>"}), ""),
        ("a.3mf", _zip({"a.stl": _stl(1)}), ""),
        ("a.zip", b"Rar!\x1a\x07\x00" + b"\0" * 60, "rar"),
        ("a.photon", b"\x19\x00\xfd\x12" + b"\0" * 60, ""),
        ("a.gco", _GCODE, ""),
        ("a.bgcode", _GCODE, "gcode"),
        ("a.m4v", b"\x00\x00\x00\x20ftypisom" + b"\0" * 60, ""),
        ("a.mov", b"\x00\x00\x00\x20ftypisom" + b"\0" * 60, "mp4"),
        ("a.mp4", b"\x00\x00\x00\x14ftypqt  " + b"\0" * 60, "mov"),
        ("a.mp4", b"\x1aE\xdf\xa3" + b"\0" * 60, ""),  # Matroska or WebM: which, the bytes do not say
        ("a.lnk", b"[InternetShortcut]\r\nURL=https://example.com\r\n", "url"),
        ("Ki-Adi-Mundi1.2_fixed.stl", _OBJ, "obj"),
        ("a.obj", _OBJ, ""),
        ("a.stl", _FBX, "fbx"),
        ("a.obj", _FBX_TEXT, "fbx"),
        ("a.stl", _GLB, "glb"),
        ("a.vrm", _GLB, ""),
        ("a.stl", _PLY, "ply"),
        ("a.stp", _STEP, ""),
        ("a.stl", _STEP, "step"),
        ("a.stl", _DAE, "dae"),
        ("a.vrml", _VRML, ""),
        ("a.txt", b"Version history\nv 1.2 3.4 5.6 was the first\nv 2 2 2\n", ""),
        ("a.mtl", b"newmtl defaultMat\nKd 0.8 0.8 0.8\nv 1 2 3\n", ""),
        # Rhino goes on in the next line after a backslash; a small ZBrush
        # export ends in a zero byte.
        (
            "Yola.stl",
            b"# Rhino\r\n\r\ng object_1\r\nv 0 1 2\r\nv 1 1 2\r\nv 0 0 2\r\nvn -0.99 -0.02 \\\r\n -0.0004\r\n",
            "obj",
        ),
        (
            "Clips_small.stl",
            b"# File exported by ZBrush version 2019\r\nv 1 2 3\nv 4 5 6\nv 7 8 9\nf 1 2 3\n\n\x00",
            "obj",
        ),
    ],
    # Named, not drawn from the bytes: a zip carries the moment it was
    # made, and xdist's workers must collect the same ids.
    ids=[
        "stl",
        "png-named-stl",
        "zip-named-url",
        "3mf-named-url",
        "lys-zip",
        "jpeg-named-png",
        "docx",
        "stl-named-3mf",
        "stl-named-obj",
        "3mf-named-stl",
        "blend-named-stl",
        "lychee-named-3mf",
        "lychee-named-lyt",
        "3mf-named-lys",
        "zip-named-3mf",
        "rar-named-zip",
        "cbddlp-named-photon",
        "gcode-named-gco",
        "gcode-named-bgcode",
        "mp4-named-m4v",
        "mp4-named-mov",
        "quicktime-named-mp4",
        "matroska-named-mp4",
        "shortcut-named-lnk",
        "obj-named-stl",
        "obj",
        "fbx-named-stl",
        "text-fbx-named-obj",
        "glb-named-stl",
        "glb-named-vrm",
        "ply-named-stl",
        "step-named-stp",
        "step-named-stl",
        "collada-named-stl",
        "vrml-named-vrml",
        "readme-with-v-lines",
        "mtl-with-a-v-line",
        "rhino-obj-going-on-in-the-next-line",
        "zbrush-obj-ending-in-a-zero-byte",
    ],
)
def test_content_ext_names_the_extension_the_bytes_call_for(tmp_path, name, data, expected):
    from omnichest3d import content_kinds

    path = tmp_path / name
    path.write_bytes(data)

    assert content_kinds.content_ext(name, data[:4096], len(data), path) == expected
