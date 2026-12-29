"""Junk removed on the way in.

A run applies the library's options to what it brings in, so a new pack
never needs cleaning later. The junk the library's Junk page switches on
goes as the download is prepared in stl_tmp; a file whose name lost its
extension is named by its content; and a download holding no model is
what the library's option for packs like that says - under *Delete
them*, one holding only pictures and documents is deleted, not imported.
Every download is a real archive the real tools extract, every library a
real folder."""

from __future__ import annotations

import io
import json
import struct
import zipfile
from pathlib import Path

import pytest

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.execution import junk
from omnichest3d.execution import runner as runner_mod
from omnichest3d.execution.journal import read_journal
from omnichest3d.execution.junk import JunkKind
from omnichest3d.execution.runner import run_batch
from omnichest3d.planning import pack_sets
from omnichest3d.planning.dryrun import run_dry_run
from omnichest3d.report.models import NeedsAttentionReason, RealUnitOutcome, UnitOutcome, deleted_as_holding_no_model
from omnichest3d.report.render import (
    render_dry_run_html,
    render_dry_run_summary_html,
    render_json,
    render_run_report_html,
    render_run_report_json,
    render_run_report_text,
    render_run_summary_html,
    render_text,
)

OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 56
FINDER = b"\x00\x00\x00\x01Bud1" + b"\0" * 40
FORK = b"\x00\x05\x16\x07\x00\x02\x00\x00Mac OS X        " + b"\0" * 64
DESKTOP_INI = "[.ShellClassInfo]\r\nIconResource=C:\\icon.ico,0\r\n".encode("utf-16")
SHORTCUT = b"[InternetShortcut]\r\nURL=https://www.thingiverse.com/thing:1\r\n"
JPEG = b"\xff\xd8\xff\xe0" + b"\0" * 60


def _stl(seed: int) -> bytes:
    return b"header".ljust(80, b"\0") + struct.pack("<I", 1) + bytes((seed + i) % 251 for i in range(50))


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buffer.getvalue()


@pytest.fixture
def cfg(tmp_path) -> Config:
    for sub in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / sub).mkdir()
    config = Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=0.0,
        free_space_safety_margin=1.0,
        render_after_run=False,
    )
    conn = library_db.connect(config.config_path)
    try:
        library_db.initialize_schema(conn)
        library_folders.sync(conn, config)
    finally:
        conn.close()
    return config


def _library(cfg) -> library_folders.LibraryFolder:
    conn = library_db.connect(cfg.config_path)
    try:
        return library_folders.folder_at(conn, cfg.stl_out_path)
    finally:
        conn.close()


def _switch(cfg, kind: JunkKind, on: bool) -> None:
    conn = library_db.connect(cfg.config_path)
    try:
        junk.switch_kind(conn, library_folders.folder_at(conn, cfg.stl_out_path), kind, on)
    finally:
        conn.close()


def _modelless(cfg, choice: str) -> None:
    conn = library_db.connect(cfg.config_path)
    try:
        library = library_folders.folder_at(conn, cfg.stl_out_path)
        library_db.set_library_folder_modelless_packs(conn, library.id, choice)
    finally:
        conn.close()


def _download(cfg, name: str, entries: dict[str, bytes]) -> Path:
    path = cfg.stl_dl_path / name
    path.write_bytes(_zip_bytes(entries))
    return path


def _pack_dir(cfg, name: str) -> Path:
    return cfg.stl_out_path / UNSORTED_CATEGORY_NAME / name


def _files(folder: Path) -> set[str]:
    return {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file() and "_img_" not in p.parts}


def _result(report, name):
    return next(r for r in report.results if r.unit.display_name == name)


def _plan(report, name):
    return next(up for up in report.unit_plans if up.unit.display_name == name)


def _journal(cfg, report, op: str) -> list[dict]:
    return [e for e in read_journal(cfg.config_path, report.run_id) if e["op"] == op]


def _sweeps(cfg, report) -> list[str]:
    return [e["detail"] for e in _journal(cfg, report, "cleanup") if "junk" in (e["detail"] or "")]


# --- junk -----------------------------------------------------------------------------


def test_a_run_removes_the_junk_the_library_switches_on_and_keeps_the_shortcuts(cfg):
    _download(
        cfg,
        "Knight.zip",
        {
            "Knight/knight.stl": _stl(1),
            "Knight/Thumbs.db": OLE,
            "Knight/desktop.ini": DESKTOP_INI,
            "Knight/parts/DS_Store": FINDER,
            "Knight/parts/_Arm.stl": FORK,
            "Knight/parts/arm.stl": _stl(2),
            "Knight/knight.blend1": b"BLENDER-v300" + b"\0" * 20,
            "Knight/download.crdownload": b"half a file",
            "Knight/thingiverse.url": SHORTCUT,
        },
    )

    report = run_batch(cfg)

    assert _result(report, "Knight").outcome is RealUnitOutcome.EXTRACTED
    assert _files(_pack_dir(cfg, "Knight")) == {"knight.stl", "parts/arm.stl", "thingiverse.url"}
    assert _sweeps(cfg, report) == ["6 junk files removed (1 Backup, 2 Mac, 1 Unfinished, 2 Windows)"]


def test_the_counted_mac_file_never_becomes_a_model(cfg):
    _download(cfg, "Knight.zip", {"Knight/knight.stl": _stl(1), "Knight/_knight.stl": FORK})

    run_batch(cfg)

    conn = library_db.connect(cfg.config_path)
    try:
        models = [row[0] for row in conn.execute("SELECT relative_path FROM models")]
    finally:
        conn.close()
    assert models == ["knight.stl"]


def test_shortcuts_go_once_the_library_switches_them_on(cfg):
    _switch(cfg, JunkKind.SHORTCUTS, True)
    _download(cfg, "Knight.zip", {"Knight/knight.stl": _stl(1), "Knight/thingiverse.url": SHORTCUT})

    run_batch(cfg)

    assert _files(_pack_dir(cfg, "Knight")) == {"knight.stl"}


def test_a_kind_switched_off_stays(cfg):
    _switch(cfg, JunkKind.WINDOWS, False)
    _download(cfg, "Knight.zip", {"Knight/knight.stl": _stl(1), "Knight/Thumbs.db": OLE})

    run_batch(cfg)

    assert _files(_pack_dir(cfg, "Knight")) == {"knight.stl", "Thumbs.db"}


def test_a_file_named_like_junk_that_is_not_stays(cfg):
    _download(
        cfg,
        "Knight.zip",
        {
            "Knight/knight.stl": _stl(1),
            "Knight/Thumbs.db": b"not a thumbnail database",
            "Knight/desktop.ini": b"no section here",
            "Knight/_model1.jpg": JPEG,
        },
    )

    run_batch(cfg)

    assert _files(_pack_dir(cfg, "Knight")) == {"knight.stl", "Thumbs.db", "desktop.ini", "_model1.jpg"}


def test_a_folder_of_only_junk_goes_and_its_pack_moves_up(cfg):
    # The Thumbs.db beside the one folder kept it from moving up.
    _download(
        cfg,
        "Knight.zip",
        {"Wrapper/Knight/knight.stl": _stl(1), "Wrapper/Thumbs.db": OLE, "Wrapper/old/Thumbs.db": OLE},
    )

    report = run_batch(cfg)

    assert _files(_pack_dir(cfg, "Knight")) == {"knight.stl"}
    assert _sweeps(cfg, report) == ["2 junk files removed (2 Windows), and 1 folder that held only junk"]


def test_junk_inside_an_inner_archive_goes_too(cfg):
    inner = _zip_bytes({"arm.stl": _stl(2), "Thumbs.db": OLE})
    _download(cfg, "Knight.zip", {"Knight/knight.stl": _stl(1), "Knight/Arm.zip": inner})

    run_batch(cfg)

    assert _files(_pack_dir(cfg, "Knight")) == {"knight.stl", "Arm/arm.stl"}


def test_a_mac_file_named_like_an_archive_no_longer_fails_the_download(cfg):
    # `._Arm.zip` with its dot lost: an archive suffix on a Mac's 4 KB of
    # Finder data, which the nested extraction would have failed on.
    _download(cfg, "Knight.zip", {"Knight/knight.stl": _stl(1), "Knight/_Arm.zip": FORK})

    report = run_batch(cfg)

    assert _result(report, "Knight").outcome is RealUnitOutcome.EXTRACTED
    assert _files(_pack_dir(cfg, "Knight")) == {"knight.stl"}


def test_the_sweep_never_touches_the_library(cfg):
    pack = _pack_dir(cfg, "Old")
    pack.mkdir(parents=True)
    (pack / "old.stl").write_bytes(_stl(5))
    (pack / "Thumbs.db").write_bytes(OLE)
    _download(cfg, "Knight.zip", {"Knight/knight.stl": _stl(1), "Knight/Thumbs.db": OLE})

    run_batch(cfg)

    assert (pack / "Thumbs.db").exists()


def test_sweep_tree_removes_only_what_it_confirms():
    # The function itself, on a tree it is handed.
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "a").mkdir()
        (root / "a" / "Thumbs.db").write_bytes(OLE)
        (root / "Thumbs.db").write_bytes(b"text")
        (root / "keep.stl").write_bytes(_stl(1))
        swept = junk.sweep_tree(root, frozenset(junk.DEFAULT_KINDS))
        assert swept.removed == {JunkKind.WINDOWS: 1}
        assert swept.folders == 1 and swept.kept == [("Thumbs.db", JunkKind.WINDOWS)]
        assert sorted(p.name for p in root.iterdir()) == ["Thumbs.db", "keep.stl"]


# --- files without an extension -------------------------------------------------------


def test_a_file_without_an_extension_is_named_by_its_content_on_the_way_in(cfg):
    _download(
        cfg,
        "Knight.zip",
        {
            "Knight/knight": _stl(1),
            "Knight/extrasZIP": _zip_bytes({"a.txt": b"x"}),
            "Knight/LICENSE": b"MIT",
        },
    )

    report = run_batch(cfg)

    # A zip named here stays a zip in the pack, as the page leaves one.
    assert _files(_pack_dir(cfg, "Knight")) == {"knight.stl", "extras.ZIP", "LICENSE"}
    relabels = sorted(
        (Path(e["source"]).name, Path(e["destination"]).name, e["detail"]) for e in _journal(cfg, report, "relabel")
    )
    assert relabels == [
        ("extrasZIP", "extras.ZIP", "no extension: a zip archive"),
        ("knight", "knight.stl", "no extension: an STL model"),
    ]
    conn = library_db.connect(cfg.config_path)
    try:
        assert [row[0] for row in conn.execute("SELECT relative_path FROM models")] == ["knight.stl"]
    finally:
        conn.close()


def test_a_named_file_never_takes_a_name_in_use(cfg):
    _download(cfg, "Knight.zip", {"Knight/knight": _stl(1), "Knight/knight.stl": _stl(2)})

    run_batch(cfg)

    pack = _pack_dir(cfg, "Knight")
    assert _files(pack) == {"knight.stl", "knight (2).stl"}
    assert (pack / "knight (2).stl").read_bytes() == _stl(1)


def test_the_same_file_beside_it_under_its_new_name_is_removed_on_the_way_in(cfg):
    """The copy goes in stl_tmp; its twin arrives."""
    _download(cfg, "Knight.zip", {"Knight/knight": _stl(1), "Knight/knight.stl": _stl(1)})

    report = run_batch(cfg)

    pack = _pack_dir(cfg, "Knight")
    assert _files(pack) == {"knight.stl"} and (pack / "knight.stl").read_bytes() == _stl(1)
    cleanups = [
        (Path(e["source"]).name, e["detail"])
        for e in _journal(cfg, report, "cleanup")
        if "no extension" in (e["detail"] or "")
    ]
    assert cleanups == [("knight", "no extension, the same file as knight.stl beside it")]
    assert _journal(cfg, report, "relabel") == []


# --- a download holding no model ------------------------------------------------------


def _pictures(cfg, name="Promo"):
    return _download(
        cfg,
        f"{name}.zip",
        {
            f"{name}/1.jpg": JPEG,
            f"{name}/2.png": b"\x89PNG\r\n\x1a\n two",
            f"{name}/readme.txt": b"hi",
            f"{name}/Thumbs.db": OLE,
        },
    )


def test_list_them_imports_it_and_the_row_says_the_junk_page_lists_it(cfg):
    _pictures(cfg)

    report = run_dry_run(cfg)

    up = _plan(report, "Promo")
    assert up.outcome is UnitOutcome.PLANNED and not deleted_as_holding_no_model(up)
    assert up.no_model.option == "review" and not up.no_model.goes
    assert up.notes[-1] == (
        "This download holds no model, only 2 pictures, 1 document, 1 junk file. "
        "The run imports the download, and the Junk page of “stl_out” lists the pack."
    )
    run = run_batch(cfg)
    assert _result(run, "Promo").outcome is RealUnitOutcome.EXTRACTED
    assert _files(_pack_dir(cfg, "Promo")) == {"1.jpg", "2.png", "readme.txt"}


def test_keep_them_imports_it_and_says_so(cfg):
    _modelless(cfg, "keep")
    _pictures(cfg)

    up = _plan(run_dry_run(cfg), "Promo")

    assert up.notes[-1] == (
        "This download holds no model, only 2 pictures, 1 document, 1 junk file. “stl_out” keeps packs without a model."
    )
    assert _result(run_batch(cfg), "Promo").outcome is RealUnitOutcome.EXTRACTED


def test_delete_them_deletes_a_download_of_pictures_and_documents_without_importing_it(cfg):
    _modelless(cfg, "delete")
    download = _pictures(cfg)
    cover = cfg.stl_dl_path / "Promo.jpg"
    cover.write_bytes(JPEG)
    _download(cfg, "Knight.zip", {"Knight/knight.stl": _stl(1)})

    report = run_dry_run(cfg)
    up = _plan(report, "Promo")
    assert deleted_as_holding_no_model(up)
    # Its folder said once, in the item's name; the picture beside it last.
    assert up.no_model.paths == ("1.jpg", "2.png", "Thumbs.db", "readme.txt", "Promo.jpg")
    # Its section says it; a note would outlive its being put in a set.
    assert not any("holds no model" in note for note in up.notes)
    assert report.summary.no_model_count == 1 and report.summary.planned_count == 2

    run = run_batch(cfg)

    result = _result(run, "Promo")
    assert result.outcome is RealUnitOutcome.SKIPPED and result.source_deleted
    assert result.needs_attention_reasons == [NeedsAttentionReason.HOLDS_NO_MODEL]
    assert result.note == (
        "Deleted: no model, only 3 pictures, 1 document, 1 junk file. “stl_out” deletes packs without a model."
    )
    assert not download.exists() and not cover.exists()
    assert not _pack_dir(cfg, "Promo").exists()
    assert list(cfg.stl_tmp_path.iterdir()) == []
    assert _files(_pack_dir(cfg, "Knight")) == {"knight.stl"}
    assert run.summary.no_model_count == 1 and run.summary.skipped_count == 0
    conn = library_db.connect(cfg.config_path)
    try:
        assert [row[0] for row in conn.execute("SELECT display_name FROM packs")] == ["Knight"]
    finally:
        conn.close()
    deletes = [Path(e["source"]).name for e in _journal(cfg, run, "delete") if e["unit_id"] == up.unit.unit_id]
    assert sorted(deletes) == ["Promo.jpg", "Promo.zip"]


def test_delete_them_imports_a_download_holding_anything_else(cfg):
    _modelless(cfg, "delete")
    _download(cfg, "Hair.zip", {"Hair/hair.dsf": b'{"file_version": "0.6.0.0"}', "Hair/promo.jpg": JPEG})

    up = _plan(run_dry_run(cfg), "Hair")

    assert not deleted_as_holding_no_model(up)
    assert up.notes[-1] == (
        "This download holds no model, only 1 picture, 1 other file: .dsf. "
        "The run imports the download, and the Junk page of “stl_out” lists the pack."
    )
    assert _result(run_batch(cfg), "Hair").outcome is RealUnitOutcome.EXTRACTED


def test_a_download_holding_a_print_file_is_not_one_holding_no_model(cfg):
    """A sliced job is not a model, and not junk
    - PrusaSlicer's G-code viewer opens one."""
    _modelless(cfg, "delete")
    _download(cfg, "Vase.zip", {"Vase/vase_0.2mm.gcode": b"; generated by PrusaSlicer\nG28\n", "Vase/vase.jpg": JPEG})

    up = _plan(run_dry_run(cfg), "Vase")

    assert not deleted_as_holding_no_model(up)
    assert not any("holds no model" in note for note in up.notes)
    assert _result(run_batch(cfg), "Vase").outcome is RealUnitOutcome.EXTRACTED


def test_a_download_whose_file_lost_its_extension_is_not_judged(cfg):
    # It may be a model the run names by its content.
    _modelless(cfg, "delete")
    _download(cfg, "Belfort.zip", {"Belfort/Belfort_v1": _stl(3), "Belfort/cover.jpg": JPEG})

    up = _plan(run_dry_run(cfg), "Belfort")
    assert up.no_model is None

    run_batch(cfg)
    assert _files(_pack_dir(cfg, "Belfort")) == {"Belfort_v1.stl", "cover.jpg"}


def test_a_download_holding_archives_is_not_judged(cfg):
    """Four zips and nothing else: the run opens archives within
    archives, so "holds no model" is not true of it."""
    _modelless(cfg, "delete")
    one_piece = _zip_bytes({"windu.stl": _stl(4)})
    images = _zip_bytes({"render.jpg": JPEG})
    _download(cfg, "Windu.zip", {"Windu/Windu (One Piece).zip": one_piece, "Windu/Windu (Images).zip": images})
    (cfg.stl_dl_path / "Windu.jpg").write_bytes(JPEG)

    report = run_dry_run(cfg)
    up = _plan(report, "Windu")
    assert up.no_model is None and not deleted_as_holding_no_model(up)
    assert not any("holds no model" in note for note in up.notes)
    assert report.summary.no_model_count == 0

    run_batch(cfg)
    assert {"Windu (One Piece)/windu.stl", "Windu (Images)/render.jpg"} <= _files(_pack_dir(cfg, "Windu"))


def test_a_download_in_a_pack_set_is_never_deleted(cfg):
    _modelless(cfg, "delete")
    _pictures(cfg)
    _download(cfg, "Knight.zip", {"Knight/knight.stl": _stl(1)})
    report = run_dry_run(cfg)
    for name in ("Promo", "Knight"):
        up = _plan(report, name)
        pack_sets.set_for(cfg.config_path, unit_id=up.unit.unit_id, name="Knight Set", source_name=name)

    report = run_dry_run(cfg)
    assert not deleted_as_holding_no_model(_plan(report, "Promo"))
    run = run_batch(cfg)

    assert run.summary.no_model_count == 0
    assert not any(r.source_deleted for r in run.results)


def test_a_run_deletes_nothing_the_extracted_download_does_not_agree_with(cfg, monkeypatch):
    _modelless(cfg, "delete")
    download = _pictures(cfg)
    monkeypatch.setattr(runner_mod.junk, "first_other_file", lambda root: "inner/model.obj")

    run = run_batch(cfg)

    assert _result(run, "Promo").outcome is RealUnitOutcome.EXTRACTED
    assert not download.exists()  # deleted as any imported download's is
    assert _files(_pack_dir(cfg, "Promo")) == {"1.jpg", "2.png", "readme.txt"}


def test_the_option_is_read_when_the_run_starts(cfg):
    # The run plans again: an option changed after the pre-check is the
    # one it follows.
    _pictures(cfg)
    assert not deleted_as_holding_no_model(_plan(run_dry_run(cfg), "Promo"))
    _modelless(cfg, "delete")

    run = run_batch(cfg)

    assert _result(run, "Promo").source_deleted


def test_the_pre_check_shows_them_in_a_section_of_their_own(cfg):
    _modelless(cfg, "delete")
    _pictures(cfg)
    _download(cfg, "Knight.zip", {"Knight/knight.stl": _stl(1)})
    report = run_dry_run(cfg)
    library_id = _library(cfg).id

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    section = html.split("<h4>Holding no model (1)</h4>", 1)[1].split("</section>", 1)[0]
    assert "Promo" in section and "Knight" not in section
    assert "2 pictures, 1 document, 1 junk file" in section
    assert f'<a href="/admin/libraries/{library_id}/cleanup?step=junk">stl_out</a>' in section
    assert "1.jpg, 2.png, Thumbs.db, readme.txt" in section
    assert 'name="pack_set"' in section  # it can still be put in a set
    assert "<tr><th>Holding no model</th><td>1</td></tr>" in render_dry_run_summary_html(report)
    planned = html.split('id="planned-units"', 1)[1]
    assert "Promo" not in planned and "Knight" in planned


def test_the_reports_say_it(cfg):
    _modelless(cfg, "delete")
    _pictures(cfg)
    report = run_dry_run(cfg)

    assert "holding no model:   1 (deleted by a run)" in render_text(report)
    assert "--- Holding no model (deleted by a run, not imported) ---" in render_text(report)
    data = json.loads(render_json(report))
    assert data["summary"]["no_model_count"] == 1
    assert data["unit_plans"][0]["no_model"]["goes"] is True

    run = run_batch(cfg)

    text = render_run_report_text(run)
    assert "Held no model:      1" in text and "--- Held no model ---" in text
    assert "Skipped units" not in text
    html = render_run_report_html(run)
    assert "<h4>Held no model (1)</h4>" in html
    assert "<tr><th>Held no model</th><td>1</td></tr>" in render_run_summary_html(run)
    assert json.loads(render_run_report_json(run))["summary"]["no_model_count"] == 1


def test_the_run_says_it_as_it_happens(cfg):
    _modelless(cfg, "delete")
    _pictures(cfg)
    said = []

    class Progress:
        def scan_started(self): ...
        def scan_finished(self, total_units): ...
        def verify_unit_started(self, *a): ...
        def verify_unit_finished(self, *a): ...
        def unit_started(self, *a): ...
        def unit_finished(self, index, total, name, original, extracted, elapsed, reasons):
            said.append(("finished", name, reasons))
        def unit_deleted(self, index, total, name, why):
            said.append(("deleted", name, why))

    run_batch(cfg, on_progress=Progress())

    assert said == [
        (
            "deleted",
            "Promo",
            "it holds no model, only 2 pictures, 1 document, 1 junk file, and “stl_out” deletes packs like that",
        ),
        ("finished", "Promo", [NeedsAttentionReason.HOLDS_NO_MODEL]),
    ]


def test_a_shortcut_is_said_as_a_document():
    # A library may keep its shortcuts.
    holds, others = junk.what_it_holds([("a/Info.txt", 10), ("a/Printinfo.url", 50), ("a/Thumbs.db", 9000)])
    assert (holds, others) == ("2 documents, 1 junk file", [])


# --- the pages ------------------------------------------------------------------------


@pytest.fixture
def client(cfg):
    from fastapi.testclient import TestClient

    from tests.unit.test_webui_library_content import _csrf
    from omnichest3d.webui.app import create_app

    with TestClient(create_app(cfg)) as c:
        r = c.get("/setup")
        c.post(
            "/setup",
            data={
                "display_name": "owner",
                "password": "testpass123",
                "confirm_password": "testpass123",
                "csrf_token": _csrf(r.text),
            },
            follow_redirects=False,
        )
        yield c


def test_the_pipeline_page_says_what_goes(client, cfg):
    # The run's own question used to list it again; it is a pop-up of one
    # sentence, and this section is where it is read.
    from tests.unit.test_webui_library_content import _precheck

    _modelless(cfg, "delete")
    _pictures(cfg)
    _download(cfg, "Knight.zip", {"Knight/knight.stl": _stl(1)})

    _precheck(client)

    page = " ".join(client.get("/admin/import").text.split())
    assert "<h4>Holding no model (1)</h4>" in page


def test_a_download_whose_name_lost_its_extension_is_filed_by_its_content(cfg):
    """`Belfort_v1`, a zip with no extension, and its picture must not be
    two orphans. The zip is a download like any other, named after
    itself, its picture its cover; a loose model without an extension is
    one too - and the row says why."""
    (cfg.stl_dl_path / "Belfort_v1").write_bytes(_zip_bytes({"a.stl": _stl(1), "b.stl": _stl(2)}))
    (cfg.stl_dl_path / "Belfort_v1.jpg").write_bytes(JPEG)
    (cfg.stl_dl_path / "Muffler").write_bytes(_stl(3))

    dry = run_dry_run(cfg)
    belfort, muffler = _plan(dry, "Belfort_v1"), _plan(dry, "Muffler")
    assert belfort.outcome is UnitOutcome.PLANNED and muffler.outcome is UnitOutcome.PLANNED
    assert "The content of “Belfort_v1” says what the file is: a zip archive." in belfort.notes
    assert "The content of “Muffler” says what the file is: an STL model." in muffler.notes

    run_batch(cfg)

    # Named as a `Belfort_v1.zip` would be: the naming chain's space.
    assert _files(_pack_dir(cfg, "Belfort v1")) == {"a.stl", "b.stl", "Belfort v1.jpg"}
    assert sorted(cfg.stl_dl_path.iterdir()) == []
    assert _files(_pack_dir(cfg, "Muffler")) == {"Muffler.stl"}
    assert not list((cfg.stl_out_path / UNSORTED_CATEGORY_NAME).glob("_orphaned_*"))
