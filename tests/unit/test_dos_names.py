"""Names that are not UTF-8, read in a DOS code page on the way in, and
a zip's own Unicode name before any code page."""

from __future__ import annotations

import os
import zipfile
import zlib
from pathlib import Path

import pytest

from omnichest3d.execution import archive_tools, dos_names

#: A name in a zip, as its bytes are.
XADREZ = b"Xadrez coloca\x87\xc6o das pe\x87as.png"


def test_a_portuguese_name_is_read_in_code_page_850():
    """437 reads 0xC6 as a box-drawing character, 850 as `ã`."""
    assert dos_names.read_name(XADREZ) == ("Xadrez colocação das peças.png", "850")


@pytest.mark.parametrize(
    "raw,read",
    [
        (b"Caf\x82.stl", "Café.stl"),  # the same letter in both
        (b"\x9aber.stl", "Über.stl"),
        (b"a\xb0b.stl", "a░b.stl"),  # nothing reads better in 850: the specification's own
    ],
)
def test_where_850_reads_no_better_437_is_kept(raw, read):
    assert dos_names.read_name(raw) == (read, "437")


def _touch(folder: Path, raw: bytes, data: bytes = b"x") -> bytes:
    path = os.path.join(os.fsencode(folder), raw)
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def test_every_name_in_a_tree_is_read_folders_too_and_utf8_is_left_alone(tmp_path):
    tree = tmp_path / "pack"
    (tree / "images").mkdir(parents=True)
    _touch(tree / "images", XADREZ, b"png")
    _touch(tree, "already ã.stl".encode(), b"stl")
    odd = os.path.join(os.fsencode(tree), b"Pe\x87as")
    os.mkdir(odd)
    _touch(Path(os.fsdecode(odd)), b"Pe\x87a 1.stl", b"one")

    renamed = dos_names.read_names(tree)

    assert sorted(p.relative_to(tree).as_posix() for p in tree.rglob("*")) == [
        "Peças", "Peças/Peça 1.stl", "already ã.stl", "images", "images/Xadrez colocação das peças.png",
    ]
    assert (tree / "images" / "Xadrez colocação das peças.png").read_bytes() == b"png"
    words = sorted(done.words(tree) for done in renamed)
    assert words == [
        ("Pe\\x87as", "Peças"),
        ("Peças/Pe\\x87a 1.stl", "Peças/Peça 1.stl"),
        ("images/Xadrez coloca\\x87\\xc6o das pe\\x87as.png", "images/Xadrez colocação das peças.png"),
    ]
    # `ç` is the same byte in both, so only the name with an `ã` decides 850.
    pages = {done.words(tree)[1]: done.code_page for done in renamed}
    assert pages == {"Peças": "437", "Peças/Peça 1.stl": "437", "images/Xadrez colocação das peças.png": "850"}


def test_a_name_already_taken_gets_a_number(tmp_path):
    tree = tmp_path / "pack"
    tree.mkdir()
    (tree / "Xadrez colocação das peças.png").write_bytes(b"first")
    _touch(tree, XADREZ, b"second")

    dos_names.read_names(tree)

    assert (tree / "Xadrez colocação das peças.png").read_bytes() == b"first"
    assert (tree / "Xadrez colocação das peças (2).png").read_bytes() == b"second"


def test_a_tree_of_utf8_names_is_left_as_it_is(tmp_path):
    tree = tmp_path / "pack"
    (tree / "Peças").mkdir(parents=True)
    (tree / "Peças" / "Rei.stl").write_bytes(b"solid")

    assert dos_names.read_names(tree) == []


# --- a zip's own Unicode name ------------


def unicode_path_field(name: str, crc_of: bytes) -> bytes:
    """Info-ZIP's Unicode Path extra field: version 1, the CRC-32 of the
    legacy name it stands for, and the name in UTF-8."""
    body = bytes([1]) + zlib.crc32(crc_of).to_bytes(4, "little") + name.encode("utf-8")
    return (0x7075).to_bytes(2, "little") + len(body).to_bytes(2, "little") + body


def zip_with_legacy_names(path: Path, entries: dict[bytes, tuple[bytes, bytes]]) -> None:
    """A zip whose names are the given bytes, with no UTF-8 mark, each
    entry with the extra field given (b"" for none). Python's zipfile
    writes no such name, so a placeholder of the same length is written
    and its bytes put right in both headers."""
    stand_ins = {}
    with zipfile.ZipFile(path, "w") as zf:
        for index, (raw, (data, extra)) in enumerate(entries.items()):
            stand_in = (f"{index:02d}" + "x" * len(raw))[: len(raw)]
            stand_ins[stand_in.encode()] = raw
            info = zipfile.ZipInfo(stand_in)
            info.extra = extra
            zf.writestr(info, data)
    blob = path.read_bytes()
    for stand_in, raw in stand_ins.items():
        assert blob.count(stand_in) == 2
        blob = blob.replace(stand_in, raw)
    path.write_bytes(blob)


GOLOVA = "Голова.stl".encode("cp866")
GLOWA = "Głowa.stl".encode("cp852")
LIMAO = "Limão.stl".encode("cp850")


def _three_legacy_names(path: Path) -> None:
    """`Голова.stl` in code page 866 with its field, `Głowa.stl` in 852
    with a field whose checksum is another name's, and `Limão.stl` in 850
    with none."""
    zip_with_legacy_names(
        path,
        {
            GOLOVA: (b"golova", unicode_path_field("Голова.stl", GOLOVA)),
            GLOWA: (b"glowa", unicode_path_field("Wrong.stl", b"another name")),
            LIMAO: (b"limao", b""),
        },
    )


def test_the_listing_names_an_entry_by_the_zips_own_unicode_name(tmp_path):
    """The field's name, where its checksum is the legacy name's, before
    any code page; the pre-check, a partial extraction and Process
    archives read the listing. A field whose checksum does not match is
    passed over, as is an entry with none: the listing reads those in
    437, as before."""
    archive = tmp_path / "Pack.zip"
    _three_legacy_names(archive)

    listed = {entry.relative_path: entry.size_bytes for entry in archive_tools.list_zip_contents(archive)}

    assert listed == {"Голова.stl": 6, GLOWA.decode("cp437"): 5, LIMAO.decode("cp437"): 5}


def test_the_run_files_an_entry_under_the_zips_own_unicode_name(tmp_path):
    """The run's own extraction: `unzip`, under the tools' UTF-8 locale,
    writes `Голова.stl` from its field, so it is never read in a code
    page; the entry whose field does not match arrives in its bytes and
    is read in 850 or 437, as is the one with none. A member asked for by
    its listed name comes out of the zip with its own bytes."""
    archive = tmp_path / "Pack.zip"
    _three_legacy_names(archive)
    tree = tmp_path / "tree"

    assert archive_tools.extract_zip(archive, tree).success
    renamed = dos_names.read_names(tree)

    assert sorted(path.name for path in tree.iterdir()) == sorted(
        ["Голова.stl", dos_names.read_name(GLOWA)[0], "Limão.stl"]
    )
    assert (tree / "Голова.stl").read_bytes() == b"golova"
    assert {done.old.name.encode("utf-8", "surrogateescape"): done.code_page for done in renamed} == {
        GLOWA: dos_names.read_name(GLOWA)[1],
        LIMAO: "850",
    }
    pulled = archive_tools.extract_single_entry(archive, "zip", "Голова.stl", tmp_path / "one")
    assert pulled is not None and pulled.read_bytes() == b"golova"
