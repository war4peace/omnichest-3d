"""One small real archive of each kind, made by that kind's own program
and checked in, through the real program that reads it, all the way into
the library.

These three run on every machine that runs the unit suite: a test that
reads whatever a download folder holds is skipped where there is none, and
a skip reads as a pass.

The archives are archive_fixtures/Pack/ as make_fixtures.sh packed it:
compressed, so each reader's decompressor runs, with a subfolder and a
name carrying an en dash. Pack/ is also the answer.

Each runs twice: under the locale the tests have, and with `LC_ALL=C` in
the server's environment. Under `C`, `unrar` wrote the en dash's file as
`Dwarf Ranger ` and the run deleted the source; the tools now get a
UTF-8 locale whatever the server's.
"""

import hashlib
import shutil
import struct
import subprocess
import zipfile
import zlib
from collections import namedtuple
from pathlib import Path

import pytest

from omnichest3d.config import Config
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.execution import containment
from omnichest3d.execution.archive_tools import TOOL_LOCALE, list_archive_contents
from omnichest3d.execution.runner import run_batch
from omnichest3d.planning import freespace as freespace_mod

FIXTURES = Path(__file__).parent / "archive_fixtures"
PACK = FIXTURES / "Pack"
KINDS = ["zip", "rar", "7z"]

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


@pytest.fixture(params=["as it is", "LC_ALL=C"])
def server_locale(request, monkeypatch):
    """The server's own locale: the tests' own, or C. A child process
    takes LC_ALL over every LC_* and LANG, and Python's coercion of a
    bare C locale (PEP 538) does not touch an LC_ALL someone set."""
    if request.param == "LC_ALL=C":
        monkeypatch.setenv("LC_ALL", "C")


@pytest.fixture(autouse=True)
def plenty_of_space(monkeypatch):
    monkeypatch.setattr(freespace_mod.shutil, "disk_usage", lambda _p: _DiskUsage(1024**4, 0, 1024**4))


def _config(tmp_path) -> Config:
    paths = {}
    for name in ("stl_dl", "stl_tmp", "stl_out", "config"):
        paths[name] = tmp_path / name
        paths[name].mkdir()
    return Config(
        stl_dl_path=paths["stl_dl"],
        stl_tmp_path=paths["stl_tmp"],
        stl_out_path=paths["stl_out"],
        config_path=paths["config"],
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
        download_probe_seconds=0.0,
    )


def _files(folder: Path) -> dict[str, bytes]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


@pytest.mark.parametrize("extension", KINDS)
def test_a_real_archive_of_each_kind_lists_what_it_holds(server_locale, extension):
    """The listing is what the pre-check plans from and what the content
    index compares with the library, each read from a different
    program's output."""
    entries = list_archive_contents(FIXTURES / f"pack.{extension}", extension)

    assert entries is not None
    assert {e.relative_path: (e.size_bytes, e.crc32) for e in entries} == {
        f"Pack/{name}": (len(data), zlib.crc32(data)) for name, data in _files(PACK).items()
    }


@pytest.mark.parametrize("extension", KINDS)
def test_a_real_archive_of_each_kind_extracts_into_the_library(server_locale, tmp_path, extension):
    cfg = _config(tmp_path)
    shutil.copyfile(FIXTURES / f"pack.{extension}", cfg.stl_dl_path / f"Dwarf Ranger.{extension}")

    report = run_batch(cfg)

    assert report.summary.total_units == 1
    assert report.summary.failed_count == 0
    assert report.summary.extracted_count == 1, [r.error_detail for r in report.results]
    (folder,) = [p for p in (cfg.stl_out_path / UNSORTED_CATEGORY_NAME).iterdir() if p.is_dir()]
    # Pack/, the one wrapper folder, compacted away as for any pack.
    assert _files(folder) == _files(PACK)
    assert list(cfg.stl_dl_path.iterdir()) == [], "a proven extraction deletes its source"
    assert [p for p in cfg.stl_tmp_path.iterdir() if p.is_dir() and p.name != "_scratch"] == []


def _a_zip_made_on_windows(path: Path) -> None:
    """Pack/ zipped the way the downloads in `stl_dl` are: made on
    Windows (create_system 0), each name with the UTF-8 flag and an NTFS
    times field. Under `LC_ALL=C`, `unzip -Z1` on a real one listed
    `Immemorial God Miniatures – The Bloodmoon League Vol. IV/` as
    `... #U2013 ...`, and so does `unzip` on this. A zip made by `zip -X`,
    like pack.zip, keeps its names under C, which is why this is built
    rather than checked in beside it."""
    ntfs_times = struct.pack("<HH4xHH3Q", 0x000A, 32, 1, 24, *[133_800_000_000_000_000] * 3)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in sorted(_files(PACK).items()):
            info = zipfile.ZipInfo(f"Pack/{name}", date_time=(2026, 1, 15, 3, 12, 6))
            info.create_system = 0
            info.extra = ntfs_times
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data)


def test_a_zip_made_on_windows_keeps_its_names(server_locale, tmp_path):
    cfg = _config(tmp_path)
    _a_zip_made_on_windows(cfg.stl_dl_path / "Dwarf Ranger.zip")

    report = run_batch(cfg)

    assert report.summary.extracted_count == 1, [r.error_detail for r in report.results]
    (folder,) = [p for p in (cfg.stl_out_path / UNSORTED_CATEGORY_NAME).iterdir() if p.is_dir()]
    assert _files(folder) == _files(PACK)


def test_every_archive_tool_gets_a_utf_8_locale_whatever_the_server_s(monkeypatch):
    """Both places that start one: archive_tools._run, and the stream the
    containment proof reads a download's contents from - which writes no
    names, but one rule for every archive tool is the one nobody has to
    remember."""
    monkeypatch.setenv("LC_ALL", "C")
    started = []
    real_popen = subprocess.Popen

    def recording(args, **kwargs):
        started.append((args[0], kwargs["env"]["LC_ALL"] if kwargs.get("env") else None))
        return real_popen(args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", recording)
    archive = FIXTURES / "pack.rar"

    listing = list_archive_contents(archive, "rar")
    streamed = dict(containment._stream_archive(archive, "rar", listing, 30))

    assert len(started) == 2, started
    assert {locale for _program, locale in started} == {TOOL_LOCALE}
    assert streamed == {f"Pack/{name}": hashlib.sha256(data).digest() for name, data in _files(PACK).items()}
