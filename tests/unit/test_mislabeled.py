"""Tests for execution/mislabeled.py - renaming a file to the extension
its own bytes call for.

Files whose extension is not what their bytes are. Most of what is
asserted here is what it REFUSES to do, because this writes inside
stl_out and a wrong rename costs a model its name.
"""

import io
from pathlib import Path

import pytest
from PIL import Image

from tests.unit.test_junk_at_intake import cfg  # noqa: F401 - the run's fixture

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution import mislabeled
from omnichest3d.rendering import file_kind


def _png_bytes(size=(8, 8)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, (200, 40, 40)).save(buffer, format="PNG")
    return buffer.getvalue()


def _jpeg_bytes() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (10, 90, 200)).save(buffer, format="JPEG")
    return buffer.getvalue()


def _config(tmp_path) -> Config:
    for name in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / name).mkdir(exist_ok=True)
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


# --- what it recognises, and what it declines to touch ---------------------


def test_a_png_wearing_a_stl_extension_is_renamed(tmp_path):
    path = tmp_path / "card_preview_Fleur.stl"
    path.write_bytes(_png_bytes())

    item = mislabeled.inspect(path, "images/card_preview_Fleur.stl")

    assert item is not None
    assert item.kind == "PNG image"
    assert item.fixable
    assert item.target == tmp_path / "card_preview_Fleur.png"
    assert mislabeled.rename(item)
    assert not path.exists()
    assert (tmp_path / "card_preview_Fleur.png").read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_a_photoshop_document_maps_to_psd_and_not_to_png():
    """No transcoding: .psd is what the file IS. Re-encoding to PNG
    would flatten layers, which is the only option on the table that
    could lose data.

    Asserted on the mapping rather than through a fixture because Pillow
    cannot WRITE a PSD, so no test here can build one that decodes. Real
    ones do decode, and the next test covers what happens to a header
    with nothing behind it."""
    assert file_kind.true_suffix("Photoshop document") == ".psd"


def test_a_photoshop_header_with_nothing_behind_it_is_refused(tmp_path):
    path = tmp_path / "Xpose_Hornboy_Sculpture.stl"
    path.write_bytes(b"8BPS" + b"\x00" * 512)

    item = mislabeled.inspect(path, "X Pose/Xpose_Hornboy_Sculpture.stl")

    assert item.kind == "Photoshop document"
    assert not item.fixable
    assert "will not open" in item.blocked
    assert path.exists()


def test_a_real_model_is_left_completely_alone(tmp_path):
    """Binary STL has no magic at all, which is the whole reason this is
    conservative: absence of a foreign signature is the only evidence a
    .stl is really an STL."""
    path = tmp_path / "dragon.stl"
    path.write_bytes(b"exported by SomeSlicer" + b"\x00" * 200)

    assert mislabeled.inspect(path, "dragon.stl") is None


def test_a_bmp_signature_never_renames_anything(tmp_path):
    """file_kind's own example: an STL headed "BMW chassis" starts with
    BMP's entire two-byte signature. A rename driven off that would
    destroy a real model's name, so nothing under three bytes may ever
    reach _TRUE_SUFFIXES."""
    path = tmp_path / "chassis.stl"
    path.write_bytes(b"BMW chassis, exported 2026" + b"\x00" * 200)

    assert mislabeled.inspect(path, "chassis.stl") is None
    assert file_kind.true_suffix("BMP image") is None
    assert not file_kind.is_conclusive("BMP image")


def test_every_renameable_kind_has_a_conclusive_signature():
    """The invariant behind every rename this module performs."""
    for kind in file_kind._TRUE_SUFFIXES:
        assert file_kind.is_conclusive(kind), kind


def test_an_archive_named_like_a_model_is_renamed(tmp_path):
    """Renamed like any other file. As `.zip` it is at least an archive."""
    path = tmp_path / "wands.stl"
    path.write_bytes(b"PK\x03\x04" + b"\x00" * 200)

    item = mislabeled.inspect(path, "wands.stl")

    assert item.kind == "ZIP archive" and item.target.name == "wands.zip"


def test_bytes_that_will_not_decode_are_refused(tmp_path):
    """A truncated PNG called .png is a different lie from a truncated
    PNG called .stl - only the first one looks trustworthy."""
    path = tmp_path / "broken.stl"
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)

    item = mislabeled.inspect(path, "broken.stl")

    assert item.kind == "PNG image"
    assert not item.fixable
    assert "will not open" in item.blocked
    assert path.exists()


def test_an_existing_target_is_never_overwritten(tmp_path):
    """This is stl_out. The file already sitting there is somebody's."""
    path = tmp_path / "preview.stl"
    path.write_bytes(_png_bytes())
    (tmp_path / "preview.png").write_bytes(b"the one that was already here")

    item = mislabeled.inspect(path, "preview.stl")

    assert not item.fixable
    assert "already exists" in item.blocked
    assert not mislabeled.rename(item)
    assert (tmp_path / "preview.png").read_bytes() == b"the one that was already here"


def test_a_non_model_extension_is_not_this_tool_s_business(tmp_path):
    """A .jpg holding a PNG is mislabeled too, and harmless: it makes no
    phantom model row and costs no render."""
    path = tmp_path / "cover.jpg"
    path.write_bytes(_png_bytes())

    assert mislabeled.inspect(path, "cover.jpg") is None


def test_a_jpeg_named_stl_is_renamed_to_jpg(tmp_path):
    path = tmp_path / "shot.stl"
    path.write_bytes(_jpeg_bytes())

    item = mislabeled.inspect(path, "shot.stl")

    assert item.kind == "JPEG image"
    assert item.target.name == "shot.jpg"


# --- the intake sweep ------------------------------------------------------


def test_find_in_tree_reports_fixable_and_refused_together(tmp_path):
    root = tmp_path / "pack"
    (root / "images").mkdir(parents=True)
    (root / "images" / "a.stl").write_bytes(_png_bytes())
    (root / "images" / "b.stl").write_bytes(_png_bytes())
    (root / "broken.stl").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 200)
    (root / "real.stl").write_bytes(b"a genuine header" + b"\x00" * 200)
    (root / "notes.txt").write_bytes(b"hello")

    found = mislabeled.find_in_tree(root)

    assert sorted(i.relative_path for i in found if i.fixable) == ["images/a.stl", "images/b.stl"]
    assert [i.relative_path for i in found if not i.fixable] == ["broken.stl"]



# --- a non-model holding a model or an archive ---


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buffer.getvalue()


def _binary_stl(triangles: int = 2) -> bytes:
    import struct

    return b"exported".ljust(80, b"\0") + struct.pack("<I", triangles) + bytes(range(50)) * triangles


def test_a_zip_named_url_is_renamed_to_zip(tmp_path):
    """A `.url` can be a zip holding an STL, and is renamed too."""
    path = tmp_path / "Deluxe Moon Bauble - Hob3D Patreon Members Depot.url"
    path.write_bytes(_zip_bytes({"Badger yellow parts.stl": _binary_stl()}))

    item = mislabeled.inspect(path, path.name)

    assert item.fixable and item.kind == "ZIP archive"
    assert item.target.name == "Deluxe Moon Bauble - Hob3D Patreon Members Depot.zip"
    assert mislabeled.rename(item) and item.target.exists() and not path.exists()


@pytest.mark.parametrize(
    ("name", "data", "kind", "new"),
    [
        ("print.url", "3mf", "a 3MF model", "print.3mf"),
        ("part.txt", "stl", "an STL model", "part.stl"),
        ("part.jpg", "rar", "RAR archive", "part.rar"),
        ("bundle.pdf", "7z", "7z archive", "bundle.7z"),
    ],
)
def test_a_plain_file_holding_a_model_or_an_archive_gets_its_extension(tmp_path, name, data, kind, new):
    contents = {
        "3mf": _zip_bytes({"3D/3dmodel.model": b"<model/>", "[Content_Types].xml": b"<Types/>"}),
        "stl": _binary_stl(3),
        "rar": b"Rar!\x1a\x07\x01\x00" + b"\0" * 64,
        "7z": b"7z\xbc\xaf\x27\x1c" + b"\0" * 64,
    }[data]
    path = tmp_path / name
    path.write_bytes(contents)

    item = mislabeled.inspect(path, name)

    assert (item.kind, item.target.name) == (kind, new)


@pytest.mark.parametrize("name", ["report.docx", "scene.lys", "set.r00", "print.3mf", "book.epub", "set.7z.001"])
def test_a_format_that_may_be_a_zip_or_an_archives_part_is_never_renamed_for_one(tmp_path, name):
    """A `.docx` and a Lychee `.lys` are zips by their own format - two of
    300 live `.lys` were, `scene.bin` inside - and a `.r00` is a RAR set's
    volume: only the plain kinds are asked."""
    path = tmp_path / name
    rar = b"Rar!\x1a\x07\x00" + b"\0" * 64
    path.write_bytes(rar if name.endswith(("r00", "001")) else _zip_bytes({"scene.bin": b"x"}))

    assert mislabeled.inspect(path, name) is None


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("cover.png", "jpeg"),  # a picture under another picture's name stays
        ("readme.txt", "text"),
        ("_Grout.url", "fork"),  # a Mac's Finder data is the junk sweep's
    ],
)
def test_a_plain_file_holding_anything_else_is_left_alone(tmp_path, name, data):
    contents = {
        "jpeg": _jpeg_bytes(),
        "text": b"print at 0.05 mm",
        "fork": b"\x00\x05\x16\x07\x00\x02\x00\x00Mac OS X        " + b"\0" * 64,
        "pdf": b"%PDF-1.4\n",
    }[data]
    path = tmp_path / name
    path.write_bytes(contents)

    assert mislabeled.inspect(path, name) is None


def test_on_the_way_in_a_taken_name_takes_a_number(tmp_path):
    """Where a name taken left the file alone, the way in numbers it, as a
    file without an extension is: 159 of one library's PNGs named `.stl`
    have a different `.png` of their name beside them."""
    images = tmp_path / "images"
    images.mkdir()
    (images / "card_preview_Base.stl").write_bytes(_png_bytes((8, 8)))
    (images / "card_preview_Base.png").write_bytes(_png_bytes((4, 4)))
    (images / "tiny_preview_Base.stl").write_bytes(_png_bytes((8, 8)))
    (images / "TINY_PREVIEW_BASE.PNG").write_bytes(_png_bytes((4, 4)))  # taken, as Windows sees it
    (images / "x.stl").write_bytes(_png_bytes((8, 8)))
    (images / "x.STL").write_bytes(_png_bytes((6, 6)))  # two files wanting one name

    found = {item.relative_path: item.target.name for item in mislabeled.find_in_tree(tmp_path)}

    assert found == {
        "images/card_preview_Base.stl": "card_preview_Base (2).png",
        "images/tiny_preview_Base.stl": "tiny_preview_Base (2).png",
        "images/x.STL": "x.png",
        "images/x.stl": "x (2).png",
    }


def test_on_the_way_in_the_same_bytes_beside_it_is_a_copy_and_goes(tmp_path):
    (tmp_path / "card.stl").write_bytes(_png_bytes())
    (tmp_path / "card.png").write_bytes(_png_bytes())

    [item] = mislabeled.find_in_tree(tmp_path)

    assert item.copy and item.target.name == "card.png" and not mislabeled.rename(item)
    assert mislabeled.remove_copy(item)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["card.png"]


def test_a_copy_that_changed_since_it_was_found_stays(tmp_path):
    (tmp_path / "card.stl").write_bytes(_png_bytes())
    (tmp_path / "card.png").write_bytes(_png_bytes())
    [item] = mislabeled.find_in_tree(tmp_path)
    (tmp_path / "card.png").write_bytes(_png_bytes((5, 5)))

    assert not mislabeled.remove_copy(item)
    assert (tmp_path / "card.stl").exists()


def test_a_run_renames_a_zip_named_url_and_numbers_a_taken_name(cfg):  # noqa: F811 - the run's fixture
    from tests.unit.test_junk_at_intake import _download, _files, _journal, _pack_dir
    from omnichest3d.execution.runner import run_batch

    _download(
        cfg,
        "Bauble.zip",
        {
            "Bauble/bauble.stl": _binary_stl(2),
            "Bauble/Deluxe Moon Bauble.url": _zip_bytes({"Badger yellow parts.stl": _binary_stl(1)}),
            "Bauble/images/card.stl": _png_bytes((8, 8)),
            "Bauble/images/card.png": _png_bytes((4, 4)),
            "Bauble/images/same.stl": _png_bytes((3, 3)),
            "Bauble/images/same.png": _png_bytes((3, 3)),
        },
    )

    report = run_batch(cfg)

    pack = _pack_dir(cfg, "Bauble")
    assert _files(pack) == {
        "bauble.stl",
        "Deluxe Moon Bauble.zip",
        "images/card.png",
        "images/card (2).png",
        "images/same.png",
    }
    relabels = sorted((Path(e["source"]).name, Path(e["destination"]).name) for e in _journal(cfg, report, "relabel"))
    assert relabels == [("Deluxe Moon Bauble.url", "Deluxe Moon Bauble.zip"), ("card.stl", "card (2).png")]
    copies = [e["detail"] for e in _journal(cfg, report, "cleanup") if "the same file as" in (e["detail"] or "")]
    assert copies == ["a PNG image, the same file as same.png beside it"]
    conn = library_db.connect(cfg.config_path)
    try:
        assert [row[0] for row in conn.execute("SELECT relative_path FROM models")] == ["bauble.stl"]
    finally:
        conn.close()


# --- any file under another format's name ---


def _mp4() -> bytes:
    return b"\x00\x00\x00\x18ftypmp42" + b"\0" * 64


def _rar() -> bytes:
    return b"Rar!\x1a\x07\x01\x00" + b"\0" * 64


@pytest.mark.parametrize(
    ("name", "data", "new"),
    [
        ("cover.pdf", "jpeg", "cover.jpg"),
        ("notes.html", "pdf", "notes.pdf"),
        ("preview.png", "mp4", "preview.mp4"),
        ("preview.gif", "mp4", "preview.mp4"),  # a vendor's animated preview
        ("bundle.zip", "png", "bundle.png"),
        ("bundle.zip", "stl", "bundle.stl"),
        ("print.zip", "3mf", "print.3mf"),
        ("print.gcode", "png", "print.png"),
        ("part.stl", "gcode", "part.gcode"),
        ("readme.txt", "gcode", "readme.gcode"),
        ("clip.mp4", "png", "clip.png"),
        # Another format of the same kind: only a picture keeps another
        # picture's name.
        ("clip.mov", "mp4", "clip.mp4"),
        ("bundle.zip", "rar", "bundle.rar"),
        ("part.obj", "stl", "part.stl"),
        ("part.stl", "3mf", "part.3mf"),
        ("Shrike2.3mf", "stl", "Shrike2.stl"),
    ],
    ids=lambda value: value if isinstance(value, str) else None,
)
def test_any_file_under_another_formats_name_gets_its_own(tmp_path, name, data, new):
    contents = {
        "jpeg": _jpeg_bytes(),
        "pdf": b"%PDF-1.4\n" + b"\0" * 64,
        "mp4": _mp4(),
        "png": _png_bytes(),
        "stl": _binary_stl(3),
        "3mf": _zip_bytes({"3D/3dmodel.model": b"<model/>"}),
        "gcode": b";FLAVOR:Marlin\nG28\n",
        "rar": _rar(),
    }[data]
    path = tmp_path / name
    path.write_bytes(contents)

    item = mislabeled.inspect(path, name)

    assert item is not None and item.target.name == new


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("cover.jpg", "webp"),  # a picture keeps another picture's name
        ("cover.png", "jpeg"),
        ("job.photon", "cbddlp"),  # one format, two names
        ("print.sl1", "zip"),  # a zip by its own format
        ("print.3mf", "zip"),
        ("scene.lys", "zip"),
        ("drawing.ai", "pdf"),  # an extension the rule does not know
        ("thing.dat", "png"),
    ],
    ids=lambda value: value if isinstance(value, str) else None,
)
def test_a_picture_another_name_of_its_format_or_an_unknown_name_is_left_alone(tmp_path, name, data):
    contents = {
        "webp": b"RIFF\0\0\0\0WEBPVP8 " + b"\0" * 64,
        "jpeg": _jpeg_bytes(),
        "mp4": _mp4(),
        "rar": _rar(),
        "stl": _binary_stl(3),
        "3mf": _zip_bytes({"3D/3dmodel.model": b"<model/>"}),
        "cbddlp": b"\x19\x00\xfd\x12" + b"\0" * 64,
        "zip": _zip_bytes({"a.bin": b"x"}),
        "pdf": b"%PDF-1.4\n" + b"\0" * 64,
        "png": _png_bytes(),
    }[data]
    path = tmp_path / name
    path.write_bytes(contents)

    assert mislabeled.inspect(path, name) is None
