"""Blender files judged by their run of blocks
(rendering/integrity.judge_blend).

The files here are built block by block the way Blender writes them: a
12-byte header - `BLENDER`, `-` for 8-byte pointers or `_` for 4, `v`
for little-endian or `V` for big, the version - then blocks of code,
length, old pointer, SDNA index and count, DNA1 among them, and ENDB.
Measured on the real thing: of all 5,611 `.blend` files in the two
libraries, 5,610 walk to their end and one stops partway through a
block."""

from __future__ import annotations

import dataclasses
import gzip
import logging
import sqlite3
import struct
from compression import zstd

import pytest

from tests.unit.test_corrupted_check import BEFORE, STL_LIB, _draw, _ids, _verdicts
from tests.unit.test_import_review import _import
from tests.unit.test_library_walks import _config as _library_config
from tests.unit.test_library_walks import _conn as _library_conn
from tests.unit.test_model_checks import _checks
from tests.unit.test_thumbnailing import _config, _conn, _make_dest, _record_pack, _sized
from omnichest3d.execution import model_checks
from omnichest3d.execution.model_checks import check_drawn_models
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.thumbnailing import generate_missing_thumbnails
from omnichest3d.rendering import blend_thumbnail
from omnichest3d.rendering.integrity import CUT_SHORT, DAMAGED, EMPTY, NO_MODEL, SOUND, Verdict, judge_blend
from omnichest3d.rendering.model_reading import CHECKED_EXTS, read_model
from omnichest3d.rendering.result import RenderResult, SkipReason
from omnichest3d.webui import mesh_export

PICTURE = struct.pack("<ii", 2, 2) + bytes((255, 0, 0, 255)) * 2 + bytes((0, 0, 255, 255)) * 2
#: What a small scene holds, in the order Blender writes it.
BLOCKS = [
    (b"REND", b"\0" * 32),
    (b"TEST", PICTURE),
    (b"GLOB", b"\0" * 64),
    (b"OB\0\0", b"\x01" * 200),
    (b"DATA", b"\x02" * 5000),
    (b"DNA1", b"SDNA" + b"\0" * 60),
]


def _block(code: bytes, body: bytes = b"", *, pointer: int = 8, order: str = "<") -> bytes:
    old = struct.pack(order + ("Q" if pointer == 8 else "I"), 0x1234)
    return code + struct.pack(order + "i", len(body)) + old + struct.pack(order + "ii", 0, 1) + body


def _header(pointer: int = 8, order: str = "<", version: bytes = b"279") -> bytes:
    return b"BLENDER" + {8: b"-", 4: b"_"}[pointer] + {"<": b"v", ">": b"V"}[order] + version


def _blend(blocks=BLOCKS, *, pointer: int = 8, order: str = "<") -> bytes:
    body = b"".join(_block(code, payload, pointer=pointer, order=order) for code, payload in blocks)
    return _header(pointer, order) + body + _block(b"ENDB", pointer=pointer, order=order)


def _until(blocks: int) -> int:
    """Where block number `blocks` (from 0) begins, in _blend()."""
    return 12 + sum(24 + len(payload) for _code, payload in BLOCKS[:blocks])


def _write(tmp_path, data: bytes, name: str = "scene.blend"):
    path = tmp_path / name
    path.write_bytes(data)
    return path


# --- the rule --------------------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        _blend(),
        _blend(pointer=4, order=">"),  # a PowerPC Mac's, 32-bit
        gzip.compress(_blend()),  # saved compressed before Blender 3.0
        zstd.compress(_blend()),  # and since
        _blend() + b"\0" * 10,  # past ENDB: never marked
    ],
    ids=["plain", "32-bit-big-endian", "gzip", "zstd", "bytes-after-the-end"],
)
def test_a_sound_blend_walks_to_its_end(tmp_path, data):
    assert judge_blend(_write(tmp_path, data)) == SOUND


def test_a_blend_that_stops_partway_through_a_block_is_cut_short(tmp_path):
    """`Tabbies 3.blend`: 1,245,184 bytes, and its 974th block says it
    holds 3.7 MB."""
    path = _write(tmp_path, _blend()[: _until(4) + 24 + 1000])

    assert judge_blend(path) == Verdict(CUT_SHORT, "stops partway through a block, after 4 whole blocks")


def test_a_blend_that_stops_between_blocks_is_cut_short(tmp_path):
    path = _write(tmp_path, _blend()[: _until(6)])

    assert judge_blend(path) == Verdict(CUT_SHORT, "stops after 6 whole blocks, before its end")


def test_a_blend_ending_in_zero_bytes_is_cut_short(tmp_path):
    """Where the rest of a download never arrived."""
    path = _write(tmp_path, _blend()[: _until(3)] + b"\0" * 8192)

    assert judge_blend(path) == Verdict(CUT_SHORT, "ends in 8,192 zero bytes, after 3 whole blocks")


def test_a_blend_cut_inside_its_header_is_cut_short(tmp_path):
    assert judge_blend(_write(tmp_path, gzip.compress(b"BLENDER-v2"))) == Verdict(CUT_SHORT, "stops inside its header")


@pytest.mark.parametrize(
    "scramble",
    [
        lambda data, at: data[:at] + b"\xff\xfe\x01\x80" + data[at + 4 :],  # a code no block has
        lambda data, at: data[:at] + b"\0" * 24 + data[at + 24 :],  # zero bytes, the rest not
        lambda data, at: data[: at + 4] + struct.pack("<i", -5) + data[at + 8 :],  # a length below zero
    ],
    ids=["code", "zeros", "length"],
)
def test_a_block_header_that_is_scrambled_is_damaged(tmp_path, scramble):
    path = _write(tmp_path, scramble(_blend(), _until(2)))

    assert judge_blend(path) == Verdict(DAMAGED, "what follows its 2 whole blocks is not a block")


def test_a_blend_with_no_dna1_block_is_damaged(tmp_path):
    """DNA1 says how every other block is laid out: Blender reads none
    without it. Every one of the 5,610 sound real files holds one."""
    path = _write(tmp_path, _blend(BLOCKS[:-1]))

    assert judge_blend(path) == Verdict(DAMAGED, "holds no DNA1 block, which says how its other blocks are laid out")


def test_compressed_data_that_stops_early_is_cut_short(tmp_path):
    for name, pack in (("old.blend", gzip.compress), ("new.blend", zstd.compress)):
        whole = pack(_blend())
        verdict = judge_blend(_write(tmp_path, whole[: len(whole) - 40], name))

        assert verdict.kind == CUT_SHORT, name
        assert verdict.detail.startswith("its compressed data stops partway, after "), name


def test_compressed_data_that_fails_its_checksum_is_damaged(tmp_path):
    whole = bytearray(gzip.compress(_blend()))
    whole[-8] ^= 0xFF  # gzip's CRC-32 of what it holds

    assert judge_blend(_write(tmp_path, bytes(whole))) == Verdict(
        DAMAGED, "its compressed data fails its own check, after 6 whole blocks"
    )


def test_a_tail_end_of_a_blend_holds_no_model(tmp_path):
    """The two KitOps files: the rest of a Blender file that began in the
    RAR volume before, unpacked on its own."""
    path = _write(tmp_path, _blend()[_until(3) + 100 :])

    assert judge_blend(path) == Verdict(NO_MODEL, "does not begin as a Blender file does")


def test_a_compressed_file_holding_something_else_holds_no_model(tmp_path):
    path = _write(tmp_path, gzip.compress(b"solid cube\nendsolid cube\n"))

    assert judge_blend(path) == Verdict(NO_MODEL, "is compressed, and what it holds is not a Blender file")


def test_a_picture_under_a_blend_s_name_is_the_extensions_check_s(tmp_path):
    """It renames it: it is not a corrupted model."""
    path = _write(tmp_path, b"\x89PNG\r\n\x1a\n" + b"\0" * 200)

    assert judge_blend(path) == SOUND


@pytest.mark.parametrize(
    "data, verdict",
    [
        (b"", Verdict(EMPTY, "is 0 bytes")),
        (b"\0" * 5000, Verdict(EMPTY, "all 5,000 of its bytes are zero")),
        (_blend([]), Verdict(EMPTY, "holds a header and no blocks")),
    ],
    ids=["zero-bytes", "all-zero", "no-blocks"],
)
def test_an_empty_blend(tmp_path, data, verdict):
    assert judge_blend(_write(tmp_path, data)) == verdict


@pytest.mark.parametrize(
    "header",
    [b"BLENDER17-01v0500", b"BLENDERxv279", b"BLENDER-vABC"],
    ids=["blender-5", "pointer", "version"],
)
def test_a_header_this_does_not_know_is_not_judged(tmp_path, header):
    """Blender 5.0's, with 64-bit block lengths: no file in either library
    has one yet."""
    path = _write(tmp_path, header + _blend()[12:])

    assert judge_blend(path) is None


def test_a_file_that_is_not_there_is_not_judged(tmp_path):
    assert judge_blend(tmp_path / "gone.blend") is None


# --- who asks ----------------------------------------------------------------


def test_the_check_job_and_the_3d_view_judge_a_blend_as_the_rule_does(tmp_path):
    path = _write(tmp_path, _blend()[:-30])

    assert "blend" in CHECKED_EXTS and "blend" in mesh_export.JUDGED_EXTS
    assert read_model(str(path), "blend").verdict == judge_blend(path)
    assert judge_blend(path).kind == CUT_SHORT


def _unread(model_path, size, orientation=None):
    """assimp, refusing what it is handed, as it refuses Tabbies 3."""
    return RenderResult.skipped(SkipReason.UNREADABLE, "AssimpError: BLEND: invalid size of file block")


def test_the_backfill_judges_a_blend_it_draws_or_fails_on(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(blend_thumbnail, "render_assimp_thumbnail", _unread)
    cfg = _config(tmp_path)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    (dest / "Tabbies 3.blend").write_bytes(_blend()[: _until(4) + 500])
    (dest / "Tabbies 2.blend").write_bytes(_blend())
    pack_id = _record_pack(conn, dest, "pack")

    with caplog.at_level(logging.INFO, logger="omnichest3d.execution.thumbnailing"):
        generate_missing_thumbnails(cfg)

    assert _checks(conn, pack_id) == {
        "Tabbies 2.blend": (None, ""),
        "Tabbies 3.blend": ("cut_short", "stops partway through a block, after 4 whole blocks"),
    }
    logged = "(Tabbies 3.blend): corrupted, cut short: stops partway through a block, after 4 whole blocks"
    assert any(r.getMessage().endswith(logged) for r in caplog.records)


def test_an_oversized_blend_given_its_saved_picture_is_judged_too(tmp_path, monkeypatch):
    """Its picture is the thumbnail; a corrupted model's preview never
    goes on the share."""
    monkeypatch.setattr(blend_thumbnail, "render_assimp_thumbnail", _unread)
    cfg = dataclasses.replace(_config(tmp_path), max_model_bytes=2 * 1024**3)
    conn = _conn(cfg)
    dest = _make_dest(tmp_path, "pack")
    (dest / "Bard.blend").write_bytes(_blend())
    (dest / "Cut.blend").write_bytes(_blend()[: _until(4) + 500])
    pack_id = _record_pack(conn, dest, "pack")
    _sized(conn, "Bard.blend", 1024**3)
    _sized(conn, "Cut.blend", 1024**3)
    conn.commit()

    result = generate_missing_thumbnails(cfg)

    assert result.rendered_count == 2
    assert _checks(conn, pack_id) == {
        "Bard.blend": (None, ""),
        "Cut.blend": ("cut_short", "stops partway through a block, after 4 whole blocks"),
    }
    assert (dest / "_img_" / "Bard.jpg").is_file()
    assert not (dest / "_img_" / "Cut.jpg").exists()


@pytest.fixture
def blend_library(tmp_path):
    """A library whose Blender files were drawn, or failed, before they
    were judged: every `.blend` of an older library."""
    config = _library_config(tmp_path, "stl_lib")
    pack = tmp_path / "stl_lib" / "Cat" / "Pack"
    pack.mkdir(parents=True)
    (pack / "sound.blend").write_bytes(_blend())
    (pack / "compressed.blend").write_bytes(zstd.compress(_blend()))
    (pack / "cut.blend").write_bytes(_blend()[: _until(4) + 500])
    (pack / "fragment.blend").write_bytes(_blend()[_until(3) + 100 :])
    (pack / "future.blend").write_bytes(b"BLENDER17-01v0500" + _blend()[12:])
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    conn = _library_conn(config)
    conn.row_factory = sqlite3.Row
    ids = _ids(conn)
    for name in ("sound.blend", "compressed.blend", "future.blend"):
        _draw(conn, ids[name], "thumbnail", BEFORE)
    for name in ("cut.blend", "fragment.blend"):
        _draw(conn, ids[name], "failure", BEFORE)
    conn.commit()
    yield config, conn, ids
    conn.close()


def test_check_them_reads_every_blend_drawn_before(blend_library):
    config, conn, ids = blend_library
    assert model_checks.to_check(conn, STL_LIB) == 5

    result = check_drawn_models(config, STL_LIB, in_process=True)

    verdicts = _verdicts(conn)
    assert verdicts[ids["sound.blend"]] == verdicts[ids["compressed.blend"]] == (None, "")
    assert verdicts[ids["cut.blend"]] == (CUT_SHORT, "stops partway through a block, after 4 whole blocks")
    assert verdicts[ids["fragment.blend"]] == (NO_MODEL, "does not begin as a Blender file does")
    # Blender 5.0's header is passed over unjudged, and not asked for
    # again until the library is read again.
    assert ids["future.blend"] not in verdicts
    assert result.visited == 5 and result.corrupted == 2 and result.unreadable == 1
    assert model_checks.to_check(conn, STL_LIB) == 0
