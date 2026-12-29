"""Proving a download is already in the library before a run deletes it
(execution/containment.py).

Every archive is real bytes built in the test and decompressed by the
real tools, and one test forges a file whose size and CRC32 match a
library file byte for byte while its content differs - the case CRC32
alone cannot tell apart, and the reason nothing is deleted on it.
"""

import os
import subprocess
import zipfile
import zlib
from pathlib import Path

import pytest

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.discovery.models import IntakeKind
from omnichest3d.discovery.scanner import scan_stl_dl
from omnichest3d.execution import content_index
from omnichest3d.execution.containment import prove_contained
from omnichest3d.execution.reconcile import reconcile_library

BODY = b"solid body " * 300
ARM = b"solid arm " * 200


def _crc32_table() -> list[int]:
    table = []
    for n in range(256):
        c = n
        for _ in range(8):
            c = (c >> 1) ^ 0xEDB88320 if c & 1 else c >> 1
        table.append(c)
    return table


def forge_same_crc(original: bytes) -> bytes:
    """Different bytes, the same length and the same CRC32 as `original`:
    the first byte changed, and the last four chosen to put the checksum
    back (CRC32 is linear, so four bytes can steer it anywhere)."""
    table = _crc32_table()
    top = {t >> 24: i for i, t in enumerate(table)}
    prefix = bytes([original[0] ^ 0xFF]) + original[1:-4]
    register = zlib.crc32(original) ^ 0xFFFFFFFF
    indexes = []
    for _ in range(4):
        i = top[register >> 24]
        indexes.append(i)
        register = ((register ^ table[i]) << 8) & 0xFFFFFFFF
    register = zlib.crc32(prefix) ^ 0xFFFFFFFF
    tail = bytearray()
    for i in reversed(indexes):
        tail.append((register ^ i) & 0xFF)
        register = table[i] ^ (register >> 8)
    forged = prefix + bytes(tail)
    assert len(forged) == len(original) and forged != original
    assert zlib.crc32(forged) == zlib.crc32(original)
    return forged


@pytest.fixture
def cfg(tmp_path) -> Config:
    for sub in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / sub).mkdir()
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=0.0,
        free_space_safety_margin=1.0,
    )


@pytest.fixture
def conn(cfg):
    connection = library_db.connect(cfg.config_path)
    library_db.initialize_schema(connection)
    yield connection
    connection.close()


def _pack(cfg, conn, files: dict[str, bytes], name="Dragon") -> tuple[int, Path]:
    folder = cfg.stl_out_path / UNSORTED_CATEGORY_NAME / name
    for relative_path, data in files.items():
        (folder / relative_path).parent.mkdir(parents=True, exist_ok=True)
        (folder / relative_path).write_bytes(data)
    reconcile_library(cfg)
    content_index.index_library(cfg)
    pack_id = conn.execute("SELECT id FROM packs WHERE display_name = ?", (name,)).fetchone()[0]
    return pack_id, folder


def _zip(path: Path, entries: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


def _only_unit(cfg):
    (unit,) = [u for u in scan_stl_dl(cfg.stl_dl_path) if u.kind is not IntakeKind.ORPHAN]
    return unit


def _prove(conn, cfg, pack):
    pack_id, folder = pack
    return prove_contained(conn, _only_unit(cfg), pack_id, folder, timeout_seconds=60)


def test_a_zip_of_the_packs_files_is_proven(cfg, conn):
    pack = _pack(cfg, conn, {"body.stl": BODY, "arm.stl": ARM})
    _zip(cfg.stl_dl_path / "Dragon.zip", {"Dragon/body.stl": BODY, "Dragon/arm.stl": ARM, "EMPTY": b""})

    proof = _prove(conn, cfg, pack)

    assert proof.proven and proof.files == 2  # the empty file holds nothing to prove


def test_a_pack_file_dated_past_what_sqlite_can_hold_still_proves(cfg, conn):
    """Its row keeps the date wrapped into SQLite's range, and the walk's
    date is compared the same way, so the row counts as current rather
    than older than its file."""
    folder = cfg.stl_out_path / UNSORTED_CATEGORY_NAME / "Dragon"
    folder.mkdir(parents=True)
    (folder / "body.stl").write_bytes(BODY)
    year_6666_ns = 148_204_965_966 * 10**9
    os.utime(folder / "body.stl", ns=(year_6666_ns, year_6666_ns))
    pack = _pack(cfg, conn, {"arm.stl": ARM})
    _zip(cfg.stl_dl_path / "Dragon.zip", {"Dragon/body.stl": BODY, "Dragon/arm.stl": ARM})

    proof = _prove(conn, cfg, pack)

    assert proof.proven and proof.files == 2


def test_a_solid_7z_is_proven_in_one_stream(cfg, conn, tmp_path):
    pack = _pack(cfg, conn, {"body.stl": BODY, "arm.stl": ARM, "leg/leg.stl": b"solid leg " * 99})
    src = tmp_path / "src"
    (src / "leg").mkdir(parents=True)
    (src / "body.stl").write_bytes(BODY)
    (src / "arm.stl").write_bytes(ARM)
    (src / "leg" / "leg.stl").write_bytes(b"solid leg " * 99)
    subprocess.run(
        ["7z", "a", "-ms=on", str(cfg.stl_dl_path / "Dragon.7z"), "."], cwd=src, check=True, capture_output=True
    )

    proof = _prove(conn, cfg, pack)

    assert proof.proven and proof.files == 3


def test_the_same_size_and_crc32_with_other_bytes_is_not_proven(cfg, conn):
    """The whole reason a CRC32 match is reported and never deleted on."""
    pack = _pack(cfg, conn, {"body.stl": BODY})
    _zip(cfg.stl_dl_path / "Dragon.zip", {"body.stl": forge_same_crc(BODY)})

    proof = _prove(conn, cfg, pack)

    assert not proof.proven
    assert proof.why == "body.stl is not in the pack byte for byte"


def test_a_pack_file_edited_since_it_was_indexed_proves_nothing(cfg, conn):
    """The library side: a row can be older than its file. The pack is
    re-read first, so the row that matched is gone."""
    pack = _pack(cfg, conn, {"body.stl": BODY})
    _zip(cfg.stl_dl_path / "Dragon.zip", {"body.stl": BODY})
    edited = pack[1] / "body.stl"
    edited.write_bytes(BODY.replace(b"body", b"BODY"))
    os.utime(edited, ns=(1, 1))

    proof = _prove(conn, cfg, pack)

    assert not proof.proven and "body.stl is not in the pack" in proof.why


def test_the_picture_beside_an_archive_must_be_in_the_pack_too(cfg, conn):
    pack = _pack(cfg, conn, {"body.stl": BODY, "Dragon.jpg": b"\xff\xd8 cover"})
    _zip(cfg.stl_dl_path / "Dragon.zip", {"body.stl": BODY})
    (cfg.stl_dl_path / "Dragon.jpg").write_bytes(b"\xff\xd8 a different picture")

    proof = _prove(conn, cfg, pack)

    assert not proof.proven and proof.why == "Dragon.jpg is not in the pack byte for byte"


def test_a_folder_download_is_proven_file_by_file(cfg, conn):
    pack = _pack(cfg, conn, {"body.stl": BODY, "sub/arm.stl": ARM})
    folder = cfg.stl_dl_path / "Dragon"
    (folder / "sub").mkdir(parents=True)
    (folder / "body.stl").write_bytes(BODY)
    (folder / "sub" / "arm.stl").write_bytes(ARM)

    assert _prove(conn, cfg, pack).proven


def test_an_archive_that_cannot_be_read_to_the_end_is_not_proven(cfg, conn):
    pack = _pack(cfg, conn, {"body.stl": BODY})
    _zip(cfg.stl_dl_path / "Dragon.zip", {"body.stl": BODY})
    unit = _only_unit(cfg)
    data = bytearray((cfg.stl_dl_path / "Dragon.zip").read_bytes())
    start = data.index(b"body.stl") + len(b"body.stl") + 10
    data[start : start + 20] = b"\x00" * 20  # damage the compressed stream
    (cfg.stl_dl_path / "Dragon.zip").write_bytes(bytes(data))

    proof = prove_contained(conn, unit, pack[0], pack[1], timeout_seconds=60)

    assert not proof.proven
    assert proof.why == "body.stl came out of the archive short"
