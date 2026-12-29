"""Tests for the WebUI-facing HTML table renderers (report/render.py's
render_dry_run_html/render_run_report_html) - a real bug fix: the admin
pipeline dashboard used to dump the plain-text CLI report straight into
a <pre>, which is unreadable once stl_dl holds hundreds of real units.
Builds fixtures via the real dry-run/run pipeline (same pattern as
test_dryrun.py/test_runner.py) rather than hand-built dataclasses, so
these tests exercise the same data real reports contain - including
real-world filename characters ("&", "<") that must come out escaped.
"""

import re
import zipfile
from collections import namedtuple

import pytest

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.runner import run_batch
from omnichest3d.planning import freespace as freespace_mod
from omnichest3d.planning.dryrun import run_dry_run
from omnichest3d.planning import name_overrides
from omnichest3d.planning import pack_sets
from omnichest3d.planning import pack_tags
from omnichest3d.discovery.models import IntakeKind
from omnichest3d.report import render
from omnichest3d.report.render import (
    NO_MATCHING_DOWNLOAD,
    render_text,
    MIN_RENAMED_CHARS,
    PLANNED_UNITS_ELEMENT_ID,
    RefusedName,
    attention_issues,
    format_elapsed,
    format_size,
    format_size_rounded,
    format_size_short,
    format_speed,
    name_cell_id,
    CATEGORY_DATALIST_ID,
    TAGS_DATALIST_ID,
    pack_set_hold_sentences,
    pack_set_notes,
    picture_of,
    render_dry_run_html,
    render_dry_run_notes_html,
    render_dry_run_summary_html,
    render_planned_units_html,
    render_run_report_html,
    render_run_report_text,
    render_run_summary_html,
)

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


@pytest.fixture(autouse=True)
def plenty_of_space(monkeypatch):
    monkeypatch.setattr(freespace_mod.shutil, "disk_usage", lambda _p: _DiskUsage(1024**4, 0, 1024**4))


def _config(tmp_path) -> Config:
    stl_dl = tmp_path / "stl_dl"
    stl_tmp = tmp_path / "stl_tmp"
    stl_out = tmp_path / "stl_out"
    cfg_dir = tmp_path / "config"
    for d in (stl_dl, stl_tmp, stl_out, cfg_dir):
        d.mkdir()
    return Config(
        stl_dl_path=stl_dl,
        stl_tmp_path=stl_tmp,
        stl_out_path=stl_out,
        config_path=cfg_dir,
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


def _make_zip(path, entries: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


def test_planned_unit_rendered_as_table_row(tmp_path):
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "Republic Glider & Hanger.zip", {"model.stl": b"solid"})

    html = render_dry_run_html(run_dry_run(config))

    assert "<table" in html
    assert "Republic Glider &amp; Hanger" in html
    assert "<script>" not in html  # sanity: nothing raw leaks through unescaped


def test_orphan_file_appears_in_attention_required_table_with_description(tmp_path):
    config = _config(tmp_path)
    (config.stl_dl_path / "loose_photo.png").write_bytes(b"x")

    html = render_dry_run_html(run_dry_run(config))

    assert "Attention required" in html
    assert '<span class="badge badge-kind">Picture</span> loose_photo.png' in html
    assert f'<span class="badge badge-reason">{NO_MATCHING_DOWNLOAD}</span>' in html
    # What to do about it, not just the label.
    assert "No download has the name of this picture, so the picture stays in the download folder." in html


def test_orphan_file_type_buckets_shown_per_item(tmp_path):
    config = _config(tmp_path)
    (config.stl_dl_path / "photo.png").write_bytes(b"x")
    (config.stl_dl_path / "manual.pdf").write_bytes(b"x")
    (config.stl_dl_path / "readme.xyz").write_bytes(b"x")

    html = render_dry_run_html(run_dry_run(config))

    assert '<span class="badge badge-kind">Picture</span>' in html
    assert "Document" in html
    # An extension with no bucket is what the page calls the whole kind.
    assert '<span class="badge badge-reason">Unrecognized item</span>' in html


def test_the_summary_counts_attention_required_by_issue_under_its_line(tmp_path):
    """The counts the Needs-attention reasons table gave go under the
    Summary's Attention required line, and the table goes; the issues
    are named as their badges name them."""
    config = _config(tmp_path)
    (config.stl_dl_path / "loose_photo.png").write_bytes(b"x")
    (config.stl_dl_path / "another.png").write_bytes(b"x")
    _make_zip(config.stl_dl_path / "a.zip", {"model.stl": b"solid"})
    report = run_dry_run(config)

    summary = render_dry_run_summary_html(report)

    assert (
        '<tr><th>Attention required</th><td>2</td></tr>'
        '<tr class="pipeline-summary-issues"><td colspan="2">No matching download: 2</td></tr>'
    ) in summary
    assert "Needs-attention reasons" not in render_dry_run_html(report)
    assert "Other files" not in summary
    assert attention_issues(report) == [("No matching download", 2)]


def test_the_issues_are_counted_most_first_and_a_download_under_each_of_its_own(tmp_path):
    from dataclasses import replace

    from omnichest3d.report.models import NeedsAttentionReason

    config = _config(tmp_path)
    (config.stl_dl_path / "loose_photo.png").write_bytes(b"x")
    (config.stl_dl_path / "another.png").write_bytes(b"x")
    (config.stl_dl_path / "invoice.eml").write_bytes(b"x")
    report = run_dry_run(config)
    plans = {up.unit.display_name: up for up in report.unit_plans}
    plans["invoice.eml"] = replace(
        plans["invoice.eml"],
        needs_attention_reasons=[NeedsAttentionReason.UNRECOGNIZED_FORMAT, NeedsAttentionReason.PACK_SET_INCOMPLETE],
    )
    report = replace(report, unit_plans=list(plans.values()), names_not_read=["Caf\udce9.zip"])

    assert attention_issues(report) == [
        ("No matching download", 2), ("Incomplete pack set", 1), ("Name not UTF-8", 1), ("Unrecognized item", 1),
    ]


def test_the_reasons_count_table_is_not_rendered_for_a_single_unit(tmp_path):
    """Reported: "needs-attention reasons and Attention required are
    repeating the same thing". Over one unit they are - the count table
    is one row saying 1, above the row it is counting. The label and the
    description are still on the row itself, so nothing is lost with it
    gone."""
    config = _config(tmp_path)
    (config.stl_dl_path / "loose_photo.png").write_bytes(b"x")

    html = render_dry_run_html(run_dry_run(config))

    assert "Needs-attention reasons" not in html
    assert "<h4>Attention required (1)" in html
    # The row says what the item is, so the label that went with the
    # count table is not a loss.
    assert '<span class="badge badge-kind">Picture</span>' in html


def test_the_kinds_and_the_reasons_are_described(tmp_path):
    config = _config(tmp_path)
    (config.stl_dl_path / "loose_photo.png").write_bytes(b"x")
    _make_zip(config.stl_dl_path / "a.zip", {"model.stl": b"solid"})

    report = run_dry_run(config)
    html = render_dry_run_html(report)

    assert "<th>Description</th>" in html
    # Behind Notes on the Prepare tab's line: single_archive's description.
    assert "One pack contained inside a single archive" in render_dry_run_notes_html(report)
    # Attention required: the lone picture's description.
    assert "so the picture stays in the download folder." in html


def test_duplicate_pair_verified_safe_appears_in_planned_units_with_note(tmp_path):
    config = _config(tmp_path)
    folder = config.stl_dl_path / "Stillwood Forest Rose"
    folder.mkdir()
    (folder / "model.stl").write_bytes(b"x" * 100)
    _make_zip(config.stl_dl_path / "Stillwood Forest Rose.zip", {"model.stl": b"x" * 100})

    html = render_dry_run_html(run_dry_run(config))

    # One Packs section, renamed or not.
    assert "<h4>Packs (1)</h4>" in html
    assert "The folder has every file of the archive, so the run uses the folder and deletes both." in html
    # A section with nothing in it is not rendered at all.
    assert "Planned units" not in html
    assert "<h4>Attention required" not in html


def test_duplicate_pair_unresolved_shows_updated_description_and_note(tmp_path):
    config = _config(tmp_path)
    folder = config.stl_dl_path / "Pack"
    folder.mkdir()
    (folder / "model.stl").write_bytes(b"x" * 100)
    _make_zip(config.stl_dl_path / "Pack.zip", {"model.stl": b"x" * 100, "extra_only_in_archive.stl": b"z" * 20})

    html = render_dry_run_html(run_dry_run(config))

    assert "Attention required (1)" in html
    assert "Folder and archive differ" in html
    assert "The folder lacks 1 file of the archive." in html


def test_insufficient_free_space_description_is_actionable(tmp_path, monkeypatch):
    from collections import namedtuple

    from omnichest3d.planning import freespace as freespace_mod

    _DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])
    monkeypatch.setattr(freespace_mod.shutil, "disk_usage", lambda _p: _DiskUsage(0, 0, 0))

    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "a.zip", {"model.stl": b"solid"})

    html = render_dry_run_html(run_dry_run(config))

    assert "Not enough free space" in html
    assert "Free some space, then press Prepare again." in html
    # That is only actionable if the report says where. Nothing is free
    # in either folder here, so both are named.
    assert "he folder for unpacking has" in html
    assert "“stl_out” has" in html


def test_special_characters_in_display_name_are_escaped(tmp_path):
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / 'Bob\'s "Best" Model.zip', {"model.stl": b"solid"})

    html = render_dry_run_html(run_dry_run(config))

    assert 'Bob\'s "Best" Model' not in html  # raw quotes must not leak through unescaped
    assert "&#x27;" in html or "&#39;" in html
    assert "&quot;" in html


def test_renamed_column_flagged_only_when_actually_different(tmp_path):
    config = _config(tmp_path)
    # Filler-char normalization (naming rule 2) guarantees underscores
    # become spaces, so this one's Original and Renamed columns differ.
    _make_zip(config.stl_dl_path / "cool_model_name.zip", {"model.stl": b"solid"})

    html = render_dry_run_html(run_dry_run(config))

    assert 'class="renamed-diff"' in html


def test_original_column_shows_exact_filename_with_extension(tmp_path):
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "cool_model.zip", {"model.stl": b"solid"})

    html = render_dry_run_html(run_dry_run(config))

    # unit.display_name is the extension-less stem ("cool_model") - the
    # Original column must show the real filename, extension included.
    assert "cool_model.zip" in html


def test_original_column_multipart_uses_first_part_filename_only(tmp_path):
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "Hornboy.part1.rar", {"model.stl": b"solid"})
    _make_zip(config.stl_dl_path / "Hornboy.part2.rar", {"model.stl": b"solid"})

    html = render_dry_run_html(run_dry_run(config))

    assert "Hornboy.part1.rar" in html
    assert "Hornboy.part2.rar" not in html


def test_planned_units_show_actual_and_estimated_unpacked_size_columns(tmp_path):
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "a.zip", {"model.stl": b"x" * 2000})

    html = render_dry_run_html(run_dry_run(config))

    assert "<th>Actual size</th>" in html
    assert "<th>Estimated unpacked size</th>" in html
    assert "KB" in html  # a few KB compressed - adaptive unit, not "0.00 GB"


def test_estimated_unpacked_size_is_exact_for_a_real_single_archive(tmp_path):
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "a.zip", {"model.stl": b"x" * 5000})

    report = run_dry_run(config)
    html = render_dry_run_html(report)

    up = report.unit_plans[0]
    assert up.space_estimate is not None
    assert up.space_estimate.is_exact
    # 5000 real content bytes * ratio (exact/compressed) == 5000 exactly,
    # before the safety margin (which still applies same as ever).
    assert up.space_estimate.compressed_size_bytes * up.space_estimate.expansion_ratio_used == pytest.approx(5000)
    assert "~" not in html  # no "~" guess marker anywhere in the report


def test_estimated_unpacked_size_is_marked_approximate_for_dashdash_nnn(tmp_path):
    config = _config(tmp_path)
    import io

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("model.stl", b"x" * 4000)
    raw = buf.getvalue()
    midpoint = len(raw) // 2
    (config.stl_dl_path / "Pack--001.zip").write_bytes(raw[:midpoint])
    (config.stl_dl_path / "Pack--002.zip").write_bytes(raw[midpoint:])

    report = run_dry_run(config)
    html = render_dry_run_html(report)

    up = report.unit_plans[0]
    assert up.space_estimate is not None
    assert not up.space_estimate.is_exact
    assert "~" in html  # DASH_DASH_NNN can't be listed without a scratch concat


def test_multipart_actual_size_sums_all_parts(tmp_path):
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "Hornboy.part1.rar", {"model.stl": b"x" * 500})
    _make_zip(config.stl_dl_path / "Hornboy.part2.rar", {"model.stl": b"x" * 500})

    report = run_dry_run(config)
    html = render_dry_run_html(report)

    up = report.unit_plans[0]
    assert up.space_estimate is not None
    total_parts_size = sum(s.size_bytes for s in up.unit.sources)
    assert up.space_estimate.compressed_size_bytes == total_parts_size
    assert "Hornboy.part1.rar" in html


def test_renamed_and_unpacked_as_is_are_one_packs_section(tmp_path):
    """Asked: the two Planned units sections, split by whether the
    naming chain changed a name, are one, "Packs"."""
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "cool_model_name.zip", {"model.stl": b"solid"})  # renamed
    _make_zip(config.stl_dl_path / "Already Clean Name.zip", {"model.stl": b"solid"})  # unchanged

    html = render_dry_run_html(run_dry_run(config))

    assert "<h4>Packs (2)</h4>" in html
    assert "Planned units" not in html
    assert html.count('<table class="report-table report-table-planned report-grid">') == 1


def test_the_kinds_of_download_are_behind_notes_and_the_summary_counts_items(tmp_path):
    """The kinds of download, a line each, are behind Notes on the
    Prepare tab's line, and the Summary behind its
    (i) counts Items, with no Notes column."""
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "a.zip", {"model.stl": b"solid"})
    _make_zip(config.stl_dl_path / "b.zip", {"model.stl": b"solid"})
    (config.stl_dl_path / "Bust.stl").write_bytes(b"solid")
    (config.stl_dl_path / "Big.part1.rar").write_bytes(b"Rar!\x1a\x07\x01\x00" + b"x" * 64)
    (config.stl_dl_path / "Big.part2.rar").write_bytes(b"Rar!\x1a\x07\x01\x00" + b"y" * 64)

    report = run_dry_run(config)
    html = render_dry_run_html(report, editable=True, csrf_token="t")
    summary = render_dry_run_summary_html(report)

    assert "Dataset breakdown" not in html and "<h4>Summary</h4>" not in html
    assert "<tr><th>Items</th><td>4</td></tr>" in summary
    assert "Notes" not in summary and "Dataset items" not in summary
    assert re.findall(r"<li>(.*?)</li>", render_dry_run_notes_html(report)) == [
        "<strong>Loose file(s): 1</strong><br>3D model file(s) sitting directly in the download folder",
        "<strong>Multipart archives: 1</strong><br>"
        "One pack contained inside one split archive (e.g. Part 1 + Part 2)",
        "<strong>Single archive: 2</strong><br>One pack contained inside a single archive",
    ]


def test_a_picture_or_video_on_its_own_is_no_unrecognized_item(tmp_path):
    """A pack can have it, so the tool can use it."""
    config = _config(tmp_path)
    for name in ("photo.png", "clip.mp4", "invoice.eml"):
        (config.stl_dl_path / name).write_bytes(b"x")

    report = run_dry_run(config)
    html = render_dry_run_html(report)

    assert re.findall(r"<li><strong>(.*?)</strong>", render_dry_run_notes_html(report)) == [
        "Unrecognized item: 1", "Picture: 1", "Video: 1",
    ]
    kinds = re.findall(r'<span class="badge badge-kind">([^<]+)</span> ([^<]+)<', html)
    assert sorted(kinds) == [("Picture", "photo.png"), ("Unrecognized item", "invoice.eml"), ("Video", "clip.mp4")]
    assert html.count(f'<span class="badge badge-reason">{NO_MATCHING_DOWNLOAD}</span>') == 2


def test_no_text_of_the_page_names_a_folder_by_its_setting():
    """A reader knows the download folder, not `stl_dl`."""
    texts = [
        *render._KIND_DESCRIPTIONS.values(), *render._MEDIA_DESCRIPTIONS.values(),
        *render._REASON_DESCRIPTIONS.values(), render.UNRECOGNIZED_HELP, render.NAME_NOT_READ,
    ]
    assert not [text for text in texts if re.search(r"\bstl_(dl|tmp|out)\b", text)]


def test_one_kind_is_one_note(tmp_path):
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "a.zip", {"model.stl": b"solid"})

    notes = render_dry_run_notes_html(run_dry_run(config))

    assert notes.startswith('<ul class="pipeline-notes-list"><li><strong>Single archive: 1</strong>')
    assert notes.count("<li>") == 1


def test_summary_shows_duration_and_dataset_size(tmp_path):
    # The Summary table has a "Duration" row (the total pre-check
    # wall-clock time), and "Dataset size" (every unit's real size, any
    # outcome) right after "Attention required".
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "a.zip", {"model.stl": b"solid"})

    report = run_dry_run(config)
    html = render_dry_run_summary_html(report)

    assert "<th>Duration</th>" in html
    assert "<th>Total size</th>" in html
    attention_index = html.index("Attention required")
    dataset_size_index = html.index("Total size")
    assert attention_index < dataset_size_index
    assert "Pre-check:" not in html


def test_kind_labels_use_readable_overrides_not_raw_enum_text(tmp_path):
    config = _config(tmp_path)
    (config.stl_dl_path / "lone_model.stl").write_bytes(b"solid")
    _make_zip(config.stl_dl_path / "Hornboy.part1.rar", {"model.stl": b"solid"})
    _make_zip(config.stl_dl_path / "Hornboy.part2.rar", {"model.stl": b"solid"})

    report = run_dry_run(config)
    html = render_dry_run_html(report) + render_dry_run_notes_html(report)

    assert "Loose file(s)" in html
    assert "Multipart archives" in html
    assert "loose_file_group" not in html
    assert "multipart_archive_group" not in html


def test_type_column_header_used_instead_of_kind(tmp_path):
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "a.zip", {"model.stl": b"solid"})

    report = run_dry_run(config)
    html = render_dry_run_html(report)

    # The Dataset breakdown's Type column went with it into the Summary's
    # notes, and those behind Notes; the kind is never called "Kind".
    assert "<th>Kind</th>" not in html
    assert "<strong>Single archive: 1</strong>" in render_dry_run_notes_html(report)


def test_already_in_library_unit_shown_separately_from_attention_required_html(tmp_path):
    # An ALREADY_IN_LIBRARY-only unit is a routine repeat, not a real problem - it
    # must appear in its own "Already in library, skipped" section, not "Attention
    # required". Source deletion is unconditional, so the original archive is gone
    # after the first run - re-checked against a genuine re-download (same content,
    # different filename) instead. The same bytes under a new name: a rebuilt zip
    # differs by its entry timestamps (see test_runner's
    # test_second_run_deletes_a_re_downloaded_duplicate_of_already_recorded_content).
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "single.zip", {"model.stl": b"solid content"})
    download = (config.stl_dl_path / "single.zip").read_bytes()
    run_batch(config)

    (config.stl_dl_path / "single (redownloaded).zip").write_bytes(download)
    html = render_dry_run_html(run_dry_run(config))

    assert "<h4>Already in library (1)</h4>" in html
    # Every file of it is in the pack, so a run deletes it once proven -
    # and the page says so before anybody presses Run.
    assert "deletes the download only when all of them are the same" in html
    # Not "(0)": a section with nothing in it is not rendered at all, so
    # its absence IS the separation being kept. The <h4>, because
    # "Attention required" is also a row label in the Summary table,
    # where the count belongs and is still 0.
    assert "<h4>Attention required" not in html
    assert "single" in html


def test_render_run_report_html_extracted_and_summary(tmp_path):
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})

    report = run_batch(config)
    html = render_run_report_html(report)

    assert "<table" in html
    assert "Imported items" in html
    assert "couch_clamp" in html
    assert "<th>Type</th>" in html
    assert "<th>Kind</th>" not in html
    # The Summary is behind the Run tab's (i), Items where it said Dataset
    # items.
    assert "<h4>Summary</h4>" not in html
    assert "<tr><th>Items</th><td>1</td></tr>" in render_run_summary_html(report)


def test_the_run_report_says_where_a_pack_left_for_review_is(tmp_path, monkeypatch):
    """A pack whose place in the library was taken during the run stays in
    the run's folder, and its row says where."""
    import omnichest3d.execution.arrivals as arrivals_mod

    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})
    real_compact = arrivals_mod.compact_destination

    def compact_then_the_place_is_taken(dest_dir):
        steps = real_compact(dest_dir)
        (config.stl_out_path / "_UNSORTED" / "couch clamp").mkdir(parents=True)
        return steps

    monkeypatch.setattr(arrivals_mod, "compact_destination", compact_then_the_place_is_taken)

    report = run_batch(config)
    html = render_run_report_html(report)

    assert f"The unpacked files are in {report.stl_tmp_root / 'couch clamp'}." in html


def test_render_run_report_html_escapes_special_characters(tmp_path):
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "Fish & Chips.zip", {"model.stl": b"solid"})

    html = render_run_report_html(run_batch(config))

    assert "Fish &amp; Chips" in html


def test_render_run_report_html_shows_size_time_and_speed_columns(tmp_path):
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid " * 100})

    report = run_batch(config)
    r = next(res for res in report.results if res.unit.display_name == "couch_clamp")
    assert r.original_size_bytes > 0
    assert r.extracted_size_bytes == len(b"solid " * 100)
    assert r.elapsed_seconds >= 0

    html = render_run_report_html(report)
    assert "<th>Original size</th>" in html
    assert "<th>Unpacked size</th>" in html
    assert "<th>Time</th>" in html
    assert "<th>Speed</th>" in html


def test_destination_collision_reason_labeled_already_extracted(tmp_path, monkeypatch):
    # Real user feedback: "Destination collision stl out" read as
    # alarming/technical for what's overwhelmingly the routine "this was
    # already extracted here before" case.
    import omnichest3d.execution.arrivals as arrivals_mod

    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "pack.zip", {"model.stl": b"x"})

    real_compact = arrivals_mod.compact_destination

    def compact_then_simulate_concurrent_write(dest_dir):
        steps = real_compact(dest_dir)
        (config.stl_out_path / "_UNSORTED" / "pack").mkdir(parents=True)
        return steps

    monkeypatch.setattr(arrivals_mod, "compact_destination", compact_then_simulate_concurrent_write)

    html = render_run_report_html(run_batch(config))

    # "Name already taken": the badge said "Already extracted", which is
    # the one thing this reason means the tool could NOT establish - a
    # unit whose content IS in the library is matched by hash and gets
    # its own section instead.
    assert "Name already taken" in html
    assert "Destination collision stl out" not in html


def test_extracted_units_section_appears_before_skipped_units(tmp_path, monkeypatch):
    # Real user feedback: "what was actually done" is more interesting
    # than "what was skipped" - Extracted must render first.
    import omnichest3d.execution.arrivals as arrivals_mod

    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "good.zip", {"model.stl": b"solid"})
    _make_zip(config.stl_dl_path / "collides.zip", {"model.stl": b"x"})

    real_compact = arrivals_mod.compact_destination

    def compact_then_collide_only_for_collides(dest_dir):
        steps = real_compact(dest_dir)
        if dest_dir.name == "collides":
            (config.stl_out_path / "_UNSORTED" / "collides").mkdir(parents=True)
        return steps

    monkeypatch.setattr(arrivals_mod, "compact_destination", compact_then_collide_only_for_collides)

    html = render_run_report_html(run_batch(config))

    extracted_index = html.index("Imported items")
    skipped_index = html.index("Skipped items")
    assert extracted_index < skipped_index


def test_already_in_library_unit_shown_separately_in_run_report_html(tmp_path):
    # Source deletion is unconditional, so the original archive is gone
    # after the first run - the second run instead sees a genuine
    # re-download (same content, different filename).
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "single.zip", {"model.stl": b"solid content"})
    download = (config.stl_dl_path / "single.zip").read_bytes()  # the same bytes again below
    run_batch(config)  # first run - records into library_db

    (config.stl_dl_path / "single (redownloaded).zip").write_bytes(download)
    report = run_batch(config)  # second run sees the redownload
    html = render_run_report_html(report)

    assert "<h4>Already in library (1)</h4>" in html
    # What the run did with it: deleted, every file proven.
    assert "<th>What the run did</th>" in html
    assert "Deleted: the one file is in the pack" in html
    assert "<td>1 (1 deleted)</td>" in render_run_summary_html(report)
    assert "Skipped units (1)" not in html
    assert "single" in html


# A unit whose files reached stl_out but whose packs row was refused (a
# unit_id/stl_out_path conflict, or any other db problem) used to sit in
# "Extracted items" beside genuinely accepted ones, with the reason
# nowhere but server.log. It gets its own section, and is taken OUT of
# the success list so neither table can be misread.
def _conflict_on_record(monkeypatch):
    def _raise(*args, **kwargs):
        raise library_db.PackConflictError("cannot record it: that path is already held by another pack")

    monkeypatch.setattr(library_db, "record_accepted_unit", _raise)


def test_extracted_but_not_recorded_shown_separately_in_run_report_html(tmp_path, monkeypatch):
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})
    _conflict_on_record(monkeypatch)

    report = run_batch(config)
    html = render_run_report_html(report)

    assert "Not listed in the library yet (1)" in html
    assert "already held by another pack" in html
    assert "couch_clamp" in html
    assert "<h4>Imported items (0)</h4>" in html  # not double-listed as a success
    # ...and the summary count says where the missing one went, so the
    # tables below it add up.
    assert "<tr><th>Extracted</th><td>1 (1 not recorded)</td></tr>" in render_run_summary_html(report)


def test_refresh_library_adds_the_packs_the_run_could_not_list(tmp_path, monkeypatch):
    """What the section tells the reader to do."""
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})
    with monkeypatch.context() as patched:
        _conflict_on_record(patched)
        assert "Refresh the library to add them." in render_run_report_html(run_batch(config))

    reconcile_library(config)

    conn = library_db.connect(config.database_path)
    assert [pack["display_name"] for pack in library_db.list_packs(conn)] == ["couch clamp"]
    conn.close()
    assert "<h4>Already in library (1)</h4>" in render_dry_run_html(run_dry_run(config))


def test_extracted_but_not_recorded_section_absent_when_everything_recorded(tmp_path):
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})

    report = run_batch(config)
    html = render_run_report_html(report)

    assert "Not listed in the library yet" not in html
    assert "<h4>Imported items (1)</h4>" in html
    # No note when there is nothing to note.
    assert "<tr><th>Extracted</th><td>1</td></tr>" in render_run_summary_html(report)


def test_extracted_but_not_recorded_shown_separately_in_run_report_text(tmp_path, monkeypatch):
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "couch_clamp.zip", {"model.stl": b"solid"})
    _conflict_on_record(monkeypatch)

    text = render_run_report_text(run_batch(config))

    assert "--- Extracted but not recorded in the library ---" in text
    assert "PackConflictError" in text
    # The line that says what to actually do about it.
    assert "Refresh the library to add them." in text
    assert "Extracted:          1 (1 not recorded)" in text


def test_format_elapsed_matches_requested_mmss_mmm_format():
    # The exact example given directly: "done in 00:01.867".
    assert format_elapsed(1.867) == "00:01.867"
    assert format_elapsed(0) == "00:00.000"
    assert format_elapsed(65.5) == "01:05.500"


def test_one_size_is_one_figure_however_it_is_written():
    """stl_lib was 897.72 GB in the task list and 964 GB in its
    statistics."""
    stl_lib = 963_920_000_000
    assert (format_size(stl_lib), format_size_short(stl_lib), format_size_rounded(stl_lib)) == (
        "963.92 GB", "963.9 GB", "964 GB",
    )
    assert format_size(999) == "999 B" and format_size(1000) == "1.00 KB"


def test_format_speed_computes_mb_per_second():
    ten_mb = 10_000_000
    assert format_speed(ten_mb, 2.0) == "5.00 MB/s"


def test_format_speed_guards_against_zero_elapsed_or_zero_bytes():
    assert format_speed(1000, 0) == ""
    assert format_speed(0, 5.0) == ""


def test_every_attention_reason_has_a_description():
    # render.py claims that every value has an entry, and this enforces
    # it. The comment above _REASON_DESCRIPTIONS explains why it matters:
    # a reason shown with no guidance is the case the table exists to
    # prevent. The next enum member cannot land silently either.
    from omnichest3d.report.models import NeedsAttentionReason
    from omnichest3d.report.render import _REASON_DESCRIPTIONS

    missing = [r.value for r in NeedsAttentionReason if not _REASON_DESCRIPTIONS.get(r.value)]
    assert missing == []


def test_a_timeout_tells_the_user_to_re_run_not_to_inspect_the_archive():
    # The whole point of splitting the reason: the action differs.
    from omnichest3d.report.render import _REASON_DESCRIPTIONS

    text = _REASON_DESCRIPTIONS["extraction_timeout"].lower()
    assert "run" in text
    assert "corrupt" not in text


# --- format_duration_coarse ---


@pytest.mark.parametrize(
    "seconds,expected",
    [
        (0, "0s"),
        (45, "45s"),
        (59.9, "59s"),
        (60, "1m 00s"),
        (750, "12m 30s"),
        (3599, "59m 59s"),
        (3600, "1h 00m"),
        (86400, "1d 00h"),
        (2_028 * 3600 + 52 * 60, "84d 12h"),
        (15123, "4h 12m"),
        (-5, "0s"),
    ],
)
def test_format_duration_coarse(seconds, expected):
    from omnichest3d.report.render import format_duration_coarse

    assert format_duration_coarse(seconds) == expected


def test_format_duration_coarse_is_not_format_elapsed():
    """format_elapsed is MM:SS.mmm because it times ONE item. Reused for
    a four-hour estimate it reads "252:00.000", which is the same
    information and useless."""
    from omnichest3d.report.render import format_duration_coarse, format_elapsed

    assert format_elapsed(15123) == "252:03.000"
    assert format_duration_coarse(15123) == "4h 12m"



@pytest.mark.parametrize(
    "seconds,expected",
    [
        (5 * 86400 + 11 * 3600 + 59 * 60, "5 days, 11 hours"),
        (86400 + 3600, "1 day, 1 hour"),
        (2 * 86400 + 59 * 60, "2 days"),
        (3 * 3600 + 5 * 60 + 30, "3 hours, 5 minutes"),
        (3600, "1 hour"),
        (12 * 60 + 59, "12 minutes"),
        (60, "1 minute"),
        (59.9, "less than a minute"),
        (-5, "less than a minute"),
    ],
)
def test_a_duration_in_words_names_two_units(seconds, expected):
    """"5 days, 11 hours left ...": the same two units format_duration_coarse
    shows, never rounded up, the smaller left out when it is zero."""
    from omnichest3d.report.render import format_duration_in_words

    assert format_duration_in_words(seconds) == expected

# --- the editable Renamed column ---


def test_names_are_plain_text_unless_editing_was_asked_for(tmp_path):
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})

    html = render_dry_run_html(run_dry_run(config))
    assert "name-cell-input" not in html
    assert "hx-post" not in html


def test_editable_names_post_to_their_own_unit(tmp_path):
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})
    report = run_dry_run(config)
    unit_id = report.unit_plans[0].unit.unit_id

    html = render_dry_run_html(report, editable=True, csrf_token="tok")
    url = f"/admin/import/units/{unit_id}/name"
    # A real form first (architecture.md, "How a page is built" - interactive elements
    # work with JavaScript off), then the htmx attributes on top of it.
    assert f'method="post" action="{url}"' in html
    assert f'hx-post="{url}"' in html
    assert 'name="new_name"' in html
    # Swaps its OWN cell and nothing else: anything wider re-renders the
    # boxes beside it from the server's state and throws away names typed
    # into them but not yet saved.
    assert f'hx-target="#{name_cell_id(unit_id)}"' in html
    assert f'<div class="name-cell-wrap" id="{name_cell_id(unit_id)}">' in html
    assert f'<div id="{PLANNED_UNITS_ELEMENT_ID}">' in html


def test_a_box_saves_itself_with_nothing_to_press(tmp_path):
    # The "use this name" button is gone: changing a value was never
    # accidental, and one button per row meant pressing any of them
    # re-rendered every other box.
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})
    report = run_dry_run(config)

    html = render_dry_run_html(report, editable=True, csrf_token="tok")

    assert "name-cell-set" not in html
    assert "Use this name" not in html
    # `change` is the browser's own "this box was left, and its value is
    # not what it was"; `submit` keeps the Enter key from navigating away
    # instead, and hx-sync collapses the pair Enter fires into one request.
    assert 'hx-trigger="change, submit"' in html
    assert 'hx-sync="this:replace"' in html
    # The input carries an id so htmx puts focus and the caret back after
    # the swap its own save triggers.
    assert f'id="name-input-{report.unit_plans[0].unit.unit_id}"' in html


def test_the_packs_table_is_on_the_fixed_grid_in_one_scroll_box(tmp_path):
    # Reported: each table sized its columns from its own rows, so the
    # Renamed box sat at a different x in each section. The two Planned
    # units tables are one, Packs; the Pack sets table shares the grid
    # and the box.
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})
    _make_zip(config.stl_dl_path / "Heron+bambu++7+colors+v2_stls.zip", {"model.stl": b"solid"})
    report = run_dry_run(config)
    assert {up.destination.stl_tmp_folder_name for up in report.unit_plans} == {
        "couch clamp",
        "Heron bambu 7 colors v2",
    }

    html = render_planned_units_html(report, editable=True, csrf_token="tok")

    # One table for both, renamed or not, on the fixed grid.
    assert html.count('class="report-table report-table-planned report-grid"') == 1
    assert html.count('<col class="col-renamed">') == 1
    # In ONE scroll box, which the Pack sets table is in too: two would
    # scroll separately, so dragging one sideways on a narrow window
    # would slide its name column out of line with the other's.
    assert html.count('class="table-scroll') == 1


def test_the_pack_name_column_is_measured_across_both_sections(tmp_path):
    """The alignment requirement: one width for both sections, so the
    editable box sits at one x. A width measured per section would put
    it wherever that section's own longest name happened to.

    The requirement is about the box itself."""
    config = _config(tmp_path)
    longest = "Emperor's_Legacy_Last_Journey_Captains_for_Topaz_Dragon_2_7z"
    _make_zip(config.stl_dl_path / f"{longest}.zip", {"model.stl": b"solid"})
    _make_zip(config.stl_dl_path / "pig.zip", {"model.stl": b"solid"})
    report = run_dry_run(config)
    # The long one is the only renamed unit, the short one the only
    # as-is unit - so a per-table measurement would give two answers.
    long_unit = next(up for up in report.unit_plans if up.unit.display_name == longest)
    name_overrides.set_name(
        config.config_path, unit_id=long_unit.unit.unit_id, name="Topaz Dragon 2", source_name=longest
    )
    report = run_dry_run(config)

    html = render_planned_units_html(report, editable=True, csrf_token="tok")

    assert "<h4>Packs (2)<span class=\"help\">" in html
    # One declaration, on the scroll box: the Packs and Pack sets tables
    # cannot disagree.
    assert html.count("--renamed-ch") == 1
    assert "--original-ch" not in html


def test_the_renamed_box_fits_the_longest_name_or_fifty_characters(tmp_path):
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "pig.zip", {"model.stl": b"solid"})
    report = run_dry_run(config)

    # Nothing near 50 characters: the floor is what applies.
    html = render_planned_units_html(report, editable=True, csrf_token="tok")
    assert f"--renamed-ch: {MIN_RENAMED_CHARS}" in html

    # A name past the floor takes the column with it, rather than being
    # typed into a box that cannot show it.
    long_name = "Emperor's Legacy Last Journey Captains for Topaz Dragon 2"
    assert len(long_name) > MIN_RENAMED_CHARS
    name_overrides.set_name(
        config.config_path,
        unit_id=report.unit_plans[0].unit.unit_id,
        name=long_name,
        source_name="pig",
    )

    html = render_planned_units_html(run_dry_run(config), editable=True, csrf_token="tok")
    assert f"--renamed-ch: {len(long_name)}" in html


def test_an_editable_report_carries_the_csrf_token_it_was_given(tmp_path):
    # The reason this HTML is built per request rather than once when the
    # job finishes: a form that works without JavaScript needs a token in
    # it, and a worker thread has no request to take one from.
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})
    html = render_dry_run_html(run_dry_run(config), editable=True, csrf_token="a-real-token")
    assert '<input type="hidden" name="csrf_token" value="a-real-token">' in html


def test_a_hand_set_name_is_marked_and_offers_a_way_back(tmp_path):
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})
    report = run_dry_run(config)
    unit_id = report.unit_plans[0].unit.unit_id
    name_overrides.set_name(config.config_path, unit_id=unit_id, name="Couch Clamp", source_name="couch clamp")

    html = render_dry_run_html(run_dry_run(config), editable=True, csrf_token="tok")
    assert 'value="Couch Clamp"' in html
    assert "is-hand-set" in html
    assert "name-cell-reset" in html
    # The reset is its own form, so neither the browser's Enter-key
    # submission nor htmx has to work out which button was meant.
    assert '<input type="hidden" name="reset" value="1">' in html


def test_an_automatic_name_offers_no_reset(tmp_path):
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})
    html = render_dry_run_html(run_dry_run(config), editable=True, csrf_token="tok")
    assert "name-cell-reset" not in html


def test_a_refused_name_keeps_what_was_typed_and_says_why(tmp_path):
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})
    report = run_dry_run(config)
    unit_id = report.unit_plans[0].unit.unit_id

    html = render_planned_units_html(
        report,
        editable=True,
        refused=RefusedName(unit_id=unit_id, attempted="a/b", message="the pack name cannot contain a slash"),
    )
    # Replacing the box's contents with the old name would throw away
    # what the person typed, leaving them nothing to correct.
    assert 'value="a/b"' in html
    assert "the pack name cannot contain a slash" in html
    assert 'aria-invalid="true"' in html


def test_a_refusal_marks_only_the_unit_it_belongs_to(tmp_path):
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})
    _make_zip(config.stl_dl_path / "spool holder.zip", {"model.stl": b"solid"})
    report = run_dry_run(config)
    first = report.unit_plans[0].unit.unit_id

    html = render_planned_units_html(
        report, editable=True, refused=RefusedName(unit_id=first, attempted="a/b", message="nope")
    )
    assert html.count("is-invalid") == 1
    assert html.count("nope") == 1


def test_a_typed_name_with_html_in_it_is_escaped(tmp_path):
    config = _config(tmp_path)
    _make_zip(config.stl_dl_path / "couch clamp.zip", {"model.stl": b"solid"})
    report = run_dry_run(config)
    unit_id = report.unit_plans[0].unit.unit_id

    html = render_planned_units_html(
        report,
        editable=True,
        refused=RefusedName(unit_id=unit_id, attempted='"><script>alert(1)</script>', message="nope"),
    )
    assert "<script>" not in html
    assert "&lt;script&gt;" in html


# --- The report's own section -------------------


def _half_a_zip(path, size=4000):
    whole = path.parent / f".{path.name}.whole"
    with zipfile.ZipFile(whole, "w") as zf:
        zf.writestr("model.stl", b"x" * size)
    path.write_bytes(whole.read_bytes()[: size // 3])
    whole.unlink()


def test_unfinished_downloads_get_their_own_section_not_attention_required(tmp_path):
    """A download queue can put 200 unfinished downloads in one report,
    and four real problems underneath them would never be read - so they
    are split out exactly as already-in-library is."""
    cfg = _config(tmp_path)
    _half_a_zip(cfg.stl_dl_path / "arriving.zip")

    html = render_dry_run_html(run_dry_run(cfg))

    assert "Still downloading or incomplete (1)" in html
    assert "<h4>Attention required" not in html
    # And it says the thing the operator needs to hear about their files.
    assert "The run leaves these downloads alone." in html


def test_the_unfinished_download_description_does_not_read_as_damage(tmp_path):
    """Its own wording matters more than most: on this installation the
    common cause is a paused or queued download, not a broken file, and a
    report that says "damaged" invites someone to delete a 2 GB archive
    that is merely waiting its turn."""
    cfg = _config(tmp_path)
    _half_a_zip(cfg.stl_dl_path / "arriving.zip")

    html = render_dry_run_html(run_dry_run(cfg))

    assert "Incomplete download" in html  # the badge, not "Incomplete archive"
    assert "may still be running, paused or waiting for its turn" in html
    assert "Press Prepare again when they have finished." in html


def test_the_text_report_splits_them_too(tmp_path):
    cfg = _config(tmp_path)
    _half_a_zip(cfg.stl_dl_path / "arriving.zip")

    text = render_text(run_dry_run(cfg))

    assert "Still downloading:    1" in text
    assert "--- Still downloading or incomplete" in text


# --- packs made of several archives (planning/pack_sets.py) ---


def _grouped(tmp_path, *, second_member=True):
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Skellion Bust.zip", {"model.stl": b"solid"})
    _make_zip(cfg.stl_dl_path / "Skellion Renders.zip", {"render.jpg": b"jpeg"})
    ids = {up.unit.display_name: up.unit.unit_id for up in run_dry_run(cfg).unit_plans}
    members = ["Skellion Bust"] + (["Skellion Renders"] if second_member else [])
    for name in members:
        pack_sets.set_for(cfg.config_path, unit_id=ids[name], name="Skellion", source_name=name)
    return cfg, run_dry_run(cfg)


def test_the_pack_sets_section_says_what_will_be_built(tmp_path):
    _cfg, report = _grouped(tmp_path)

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    assert "Pack sets (1)" in html
    assert "Ready: the run will build this pack" in html
    assert "Skellion Bust.zip &rarr; Skellion Bust/" in html


def test_a_set_s_downloads_are_listed_behind_its_file_icon(tmp_path):
    """The set's row is on the Planned tables' grid, so what each
    archive becomes is behind the file icon a planned row keeps its
    filename behind, a line each, and the count is on the stacked boxes
    where an archive's crate has its volume count. It was a "2 packs"
    button in an Archives column of its own."""
    _cfg, report = _grouped(tmp_path)

    html = render_dry_run_html(report, editable=True, csrf_token="t")
    sets = html.split('id="pack-sets"', 1)[1]

    assert (
        '<td class="file-col"><span class="file-icon" title="Skellion Bust.zip &rarr; Skellion Bust/&#10;'
        'Skellion Renders.zip &rarr; Skellion Renders/" aria-label="What the pack is made of: '
        'Skellion Bust.zip &rarr; Skellion Bust/; Skellion Renders.zip &rarr; Skellion Renders/" tabindex="0">'
    ) in sets
    assert (
        '<td class="type-col"><span class="type-icon is-pack-set" title="Pack set: 2 packs"><svg '
    ) in sets
    assert '<span class="type-count">2</span>' in sets
    assert "note-link" not in sets
    assert "<th>Archives</th>" not in sets


def test_a_set_s_cover_is_counted_apart_from_its_packs(tmp_path):
    from PIL import Image

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "League.zip", {"model.stl": b"solid"})
    Image.new("RGB", (60, 40), (200, 60, 60)).save(cfg.stl_dl_path / "painted.jpg")
    for up in run_dry_run(cfg).unit_plans:
        pack_sets.set_for(cfg.config_path, unit_id=up.unit.unit_id, name="League", source_name="x")

    html = render_dry_run_html(run_dry_run(cfg), editable=True, csrf_token="t")
    sets = html.split('id="pack-sets"', 1)[1]

    assert 'title="Pack set: 1 pack, 1 cover"' in sets
    title = re.search(r'<span class="file-icon" title="([^"]*)"', sets).group(1)
    assert "painted.jpg &rarr; the pack&rsquo;s cover" in title.split("&#10;")


def test_the_pack_sets_section_is_below_every_other_section(tmp_path):
    """Asked: above the Planned tables, the section came in over the
    rows being worked on the moment an archive was given a set name, and
    every archive added pushed them further down."""
    cfg, _report = _grouped(tmp_path)
    _make_zip(cfg.stl_dl_path / "Battle Cat.zip", {"model.stl": b"solid"})
    report = run_dry_run(cfg)

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    headings = re.findall(r"<h4>([^<(]+)", html)
    assert headings[-1] == "Pack sets "
    assert html.index("<h4>Packs (") < html.index('id="pack-sets"')
    # In the Planned tables' scroll box, so it scrolls sideways with them.
    scroll = html.index('class="table-scroll planned-scroll"')
    assert scroll < html.index('id="pack-sets"')
    assert html.count("table-scroll") == html[:scroll].count("table-scroll") + 1


def test_the_packs_and_pack_sets_explanations_are_behind_their_headings_marks(tmp_path):
    """Asked: how the name boxes work and how a pack set is made were
    paragraphs under the headings; each is the tooltip of a (?) in its
    heading now, and the page has no paragraph of either."""
    cfg, _report = _grouped(tmp_path)
    _make_zip(cfg.stl_dl_path / "Battle Cat.zip", {"model.stl": b"solid"})
    report = run_dry_run(cfg)

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    packs = html[html.index("<h4>Packs (") :]
    packs = packs[: packs.index("</h4>")]
    assert 'aria-label="About pack names" aria-describedby="packs-help"' in packs
    assert 'id="packs-help" role="tooltip">Type a name to change the name of the pack.' in packs
    sets = html[html.index("<h4>Pack sets (") :]
    sets = sets[: sets.index("</h4>")]
    assert 'aria-label="About pack sets" aria-describedby="pack-sets-help"' in sets
    assert 'role="tooltip">Give two or more downloads the same name' in sets
    assert html.count("Type a name to change") == 1
    assert html.count("Give two or more downloads") == 1
    assert '<p class="meta">Type a name' not in html
    assert '<p class="meta">Give two' not in html


def test_a_report_with_nothing_to_edit_has_no_heading_marks(tmp_path):
    """The (?) explains the boxes, so a report without them (the run's
    own, the CLI's) does without it."""
    cfg, _report = _grouped(tmp_path)
    _make_zip(cfg.stl_dl_path / "Battle Cat.zip", {"model.stl": b"solid"})

    html = render_dry_run_html(run_dry_run(cfg))

    assert "help-mark" not in html
    assert "Type over a name" not in html
    assert "Give two or more archives" not in html


def test_the_pack_sets_name_column_is_pack_set_name(tmp_path):
    """Asked: the box on a set's row names the set, so its column is
    "Pack set name"; the Packs table's stays "Pack name". On the run's
    own report too, where there is no box but the column is the same."""
    cfg, _report = _grouped(tmp_path)
    _make_zip(cfg.stl_dl_path / "Battle Cat.zip", {"model.stl": b"solid"})
    report = run_dry_run(cfg)

    for html in (render_dry_run_html(report, editable=True, csrf_token="t"), render_dry_run_html(report)):
        planned, sets = html.split('id="planned-units"', 1)[1].split('id="pack-sets"', 1)
        assert "<th></th><th>Pack name</th>" in planned
        assert "<th></th><th>Pack set name</th>" in sets
        assert "<th>Pack name</th>" not in sets


def test_the_pack_sets_table_is_on_the_planned_tables_grid(tmp_path):
    """The same columns in the same places, so the name box is at the
    same x and the same width as the Planned tables' and Category to Tags
    sit under theirs."""
    cfg, _report = _grouped(tmp_path)
    _make_zip(cfg.stl_dl_path / "Battle Cat.zip", {"model.stl": b"solid"})
    report = run_dry_run(cfg)

    html = render_dry_run_html(report, editable=True, csrf_token="t")
    planned, sets = html.split('id="planned-units"', 1)[1].split('id="pack-sets"', 1)

    colgroup = re.search(r"<colgroup>.*?</colgroup>", sets).group(0)
    heading = re.search(r"<tr><th></th>.*?</tr>", sets).group(0)
    assert colgroup == re.search(r"<colgroup>.*?</colgroup>", planned).group(0)
    # The same headings, but for the name column's, which names the set.
    assert heading.replace("<th>Pack set name</th>", "<th>Pack name</th>") == re.search(
        r"<tr><th></th>.*?</tr>", planned
    ).group(0)
    assert colgroup == (
        '<colgroup><col class="col-type"><col class="col-cover"><col class="col-file"><col class="col-renamed">'
        '<col class="col-category"><col class="col-tech"><col class="col-tags"><col class="col-pack-set">'
        '<col class="col-size"><col class="col-size-est"><col class="col-notes"></colgroup>'
    )
    assert 'class="report-table report-table-pack-sets report-grid"' in sets
    assert "col-set-state" not in html and "col-set-archives" not in html
    # Every row has a cell for every column.
    row = re.search(r'<tr><td class="type-col"><span class="type-icon is-pack-set".*?</tr>', sets, re.S).group(0)
    assert row.count("<td") == colgroup.count("<col ")
    # One set of widths, on the scroll box both are in.
    assert len(re.findall(r"--renamed-ch: (\d+)", html)) == 1
    # The state is under the name box, where a planned row says what is
    # wrong with its name.
    name_cell = row[row.index('<td class="renamed-col">') :]
    assert name_cell.index('name="new_name"') < name_cell.index("Ready: the run will build this pack")
    assert '<div class="pack-set-state" id="pack-set-state-' in name_cell


def test_a_set_s_pack_set_and_notes_cells_are_the_denied_icon(tmp_path):
    """A set does not join a set, and what it would say as a note is its
    state, under its name."""
    _cfg, report = _grouped(tmp_path)

    sets = render_dry_run_html(report, editable=True, csrf_token="t").split('id="pack-sets"', 1)[1]

    assert re.search(
        r'<td class="pack-set-col"><span class="denied set-cell-denied" role="img" '
        r'aria-label="this row is the pack set" title="this row is the pack set">',
        sets,
    )
    assert re.search(
        r'<td class="notes-col"><span class="denied set-cell-denied" role="img" '
        r'aria-label="no notes for a pack set" title="no notes for a pack set">',
        sets,
    )


def test_a_set_s_sizes_are_its_downloads_summed(tmp_path):
    from omnichest3d.report.render import format_size

    _cfg, report = _grouped(tmp_path)
    members = [up for up in report.unit_plans if up.pack_set]
    actual = sum(up.space_estimate.compressed_size_bytes for up in members)
    unpacked = sum(up.space_estimate.estimated_extracted_bytes for up in members)

    sets = render_dry_run_html(report, editable=True, csrf_token="t").split('id="pack-sets"', 1)[1]

    assert f"<td>{format_size(actual)}</td><td>{format_size(unpacked)}</td>" in sets


def test_a_held_set_s_unpacked_size_is_not_given_short(tmp_path):
    """A member held for something has no estimate, so the sum would be
    a part of the answer passed off as all of it: its size on disk still
    counts, and the unpacked size is left empty."""
    from omnichest3d.report.render import format_size

    _cfg, report, ids = _set_with_a_stuck_member(tmp_path)
    by_id = {up.unit.unit_id: up for up in report.unit_plans}
    assert by_id[ids["notes.log"]].space_estimate is None
    on_disk = sum(
        by_id[unit_id].space_estimate.compressed_size_bytes
        if by_id[unit_id].space_estimate is not None
        else by_id[unit_id].unit.total_size_bytes
        for unit_id in ids.values()
    )

    sets = render_dry_run_html(report, editable=True, csrf_token="t").split('id="pack-sets"', 1)[1]

    assert f"<td>{format_size(on_disk)}</td><td></td>" in sets


def test_a_set_s_picture_is_the_one_its_pack_will_have(tmp_path):
    """The picture that arrived with an archive in the set, as on that
    archive's own row; a picture put in the set as its cover wins, as the
    run makes it the pack's cover."""
    from PIL import Image

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Street Food.zip", {"model.stl": b"solid"})
    Image.new("RGB", (60, 40), (200, 60, 60)).save(cfg.stl_dl_path / "Street Food.jpg")
    with zipfile.ZipFile(cfg.stl_dl_path / "RTG.3mf", "w") as z:
        z.writestr("[Content_Types].xml", b"<Types/>")
        z.writestr("3D/3dmodel.model", b"<model/>")
    plans = run_dry_run(cfg).unit_plans
    for up in plans:
        pack_sets.set_for(cfg.config_path, unit_id=up.unit.unit_id, name="Alien", source_name="x")
    zip_id = next(up.unit.unit_id for up in plans if up.unit.display_name == "Street Food")

    sets = render_dry_run_html(run_dry_run(cfg), editable=True, csrf_token="t").split('id="pack-sets"', 1)[1]

    assert f'<img src="/admin/import/units/{zip_id}/cover?size=thumb"' in sets

    Image.new("RGB", (60, 40), (60, 200, 60)).save(cfg.stl_dl_path / "poster.png")
    poster = next(up for up in run_dry_run(cfg).unit_plans if up.unit.display_name.startswith("poster"))
    pack_sets.set_for(cfg.config_path, unit_id=poster.unit.unit_id, name="Alien", source_name="x")
    report = run_dry_run(cfg)
    (alien,) = report.pack_sets
    assert alien.cover_unit_ids == [poster.unit.unit_id]

    sets = render_dry_run_html(report, editable=True, csrf_token="t").split('id="pack-sets"', 1)[1]

    assert f'<img src="/admin/import/units/{poster.unit.unit_id}/cover?size=thumb"' in sets


def test_the_pack_set_name_box_is_the_same_box_as_the_renamed_one(tmp_path):
    """Reported: "Legend of the Vanada Monks - Across the Rivers" was
    cut off at "...Across the Re" - 42 characters, which is the global
    `form input[type="text"]` cap of 320px at that rule's own 0.95rem.
    The box needs a .name-cell ancestor for `.name-cell
    .name-cell-input` (0,2,0) to outrank it (0,1,1) and get `max-width:
    none` plus the --renamed-ch width promise. The same trap the Renamed
    box fell into three times (style.css)."""
    _cfg, report = _grouped(tmp_path)

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    pack_sets_block = html[html.index('id="pack-sets"') :]
    box = pack_sets_block.index('name="new_name"')
    assert '<div class="name-cell">' in pack_sets_block[:box]
    # And the wrapper is closed, so the box is inside it rather than a
    # sibling that happens to follow it.
    assert "</form></div>" in pack_sets_block


def test_a_set_that_merges_is_filed_and_tagged_on_its_own_row(tmp_path):
    """Asked, with seven archives in one set: nothing on the page could
    file the pack they make, and each archive's row still offered a Tags
    box of its own."""
    from omnichest3d.planning import pack_tags

    cfg, report = _grouped(tmp_path)
    pack_sets.set_category(cfg.config_path, name="Skellion", category="Masters")
    for up in report.unit_plans:
        pack_tags.add(cfg.config_path, unit_id=up.unit.unit_id, name="He-Man", source_name="x")
    report = run_dry_run(cfg)

    html = render_dry_run_html(report, editable=True, csrf_token="t")
    sets = html.split('id="pack-sets"', 1)[1].split("<h4>Packs (", 1)[0]

    assert "<th>Category</th><th>Tech</th><th>Tags</th>" in sets
    assert 'action="/admin/import/pack-sets/category"' in sets
    assert 'action="/admin/import/pack-sets/technology"' in sets
    assert 'name="set_name" value="Skellion"' in sets
    assert 'value="Masters"' in sets and "is-chosen" in sets
    assert 'action="/admin/import/pack-sets/tags"' in sets
    assert sets.count('<span class="tag-chip">He-Man') == 1
    # The box goes through base.html's queue, like every tag box.
    assert 'data-tag-target="pack-set-tag-chips-' in sets
    # And neither archive's row offers either box any more.
    assert re.search(r'action="/admin/import/units/[^"]+/(category|technology|tags)"', html) is None
    # Each archive's Category, Tech and Tags cell is the denied icon,
    # saying where on hover and to a screen reader, never as words in the
    # cell.
    icons = re.findall(r'<span class="denied set-cell-denied" role="img" ([^>]*)><svg ', html)
    member = 'aria-label="with its pack set" title="with its pack set"'
    assert [icon for icon in icons if icon == member] == [member] * 6
    assert ">with its pack set" not in html


def test_a_set_of_one_archive_and_its_cover_points_at_the_archive_s_row(tmp_path):
    """Nothing merges, so the archive's own boxes file and tag the pack
    - the set's row says where they are rather than offering a second
    pair that would not be honoured."""
    from PIL import Image

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "League.zip", {"model.stl": b"solid"})
    Image.new("RGB", (60, 40), (200, 60, 60)).save(cfg.stl_dl_path / "painted.jpg")
    for up in run_dry_run(cfg).unit_plans:
        pack_sets.set_for(cfg.config_path, unit_id=up.unit.unit_id, name="League", source_name="x")

    html = render_dry_run_html(run_dry_run(cfg), editable=True, csrf_token="t")
    sets = html.split('id="pack-sets"', 1)[1].split("<h4>Packs (", 1)[0]

    # Category, Tech and Tags: the denied icon, saying it on hover and to
    # a screen reader, and never as words in the cell, which in columns
    # that narrow ran into each other.
    icons = re.findall(r'<span class="denied set-cell-denied" role="img" ([^>]*)><svg ', sets)
    assert icons == ['aria-label="on the archive&rsquo;s row" title="on the archive&rsquo;s row"'] * 3 + [
        'aria-label="this row is the pack set" title="this row is the pack set"',
        'aria-label="no notes for a pack set" title="no notes for a pack set"',
    ]
    assert ">on the archive" not in sets
    assert "pack-sets/category" not in sets
    assert "pack-sets/technology" not in sets
    assert 'action="/admin/import/units/' in html.split("<h4>Packs (", 1)[1].split('id="pack-sets"', 1)[0]


def test_a_model_file_in_a_set_is_listed_as_going_in_the_pack_itself(tmp_path):
    """The set's Archives button counts it as a file, not a pack, and
    its line says where it goes."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Street Food.zip", {"model.stl": b"solid"})
    with zipfile.ZipFile(cfg.stl_dl_path / "RTG.3mf", "w") as z:
        z.writestr("[Content_Types].xml", b"<Types/>")
        z.writestr("3D/3dmodel.model", b"<model/>")
    for up in run_dry_run(cfg).unit_plans:
        pack_sets.set_for(cfg.config_path, unit_id=up.unit.unit_id, name="Alien", source_name="x")

    html = render_dry_run_html(run_dry_run(cfg), editable=True, csrf_token="t")
    sets = html.split('id="pack-sets"', 1)[1].split("<h4>Packs (", 1)[0]

    assert 'title="Pack set: 1 pack, 1 file"' in sets
    title = re.search(r'<span class="file-icon" title="([^"]*)"', sets).group(1)
    assert sorted(title.split("&#10;")) == [
        "RTG.3mf &rarr; the pack&rsquo;s root",
        "Street Food.zip &rarr; Street Food/",
    ]


def test_the_set_s_category_and_tags_are_the_webui_s_only(tmp_path):
    _cfg, report = _grouped(tmp_path)

    html = render_dry_run_html(report)
    sets = html.split('id="pack-sets"', 1)[1]

    assert "<th>Category</th>" not in sets
    assert "<th>Pack set</th>" not in sets and "<th>Cover</th>" not in sets
    assert "--category-w: 0rem" in html and "--tags-w: 0rem" in html


def test_the_text_and_json_reports_say_where_a_set_is_filed(tmp_path):
    import json

    from omnichest3d.planning import pack_tags
    from omnichest3d.report.render import render_json

    cfg, report = _grouped(tmp_path)
    pack_sets.set_category(cfg.config_path, name="Skellion", category="Masters")
    pack_tags.add(
        cfg.config_path, unit_id=report.unit_plans[0].unit.unit_id, name="He-Man", source_name="x"
    )
    report = run_dry_run(cfg)

    assert "Skellion (2 archives): ready, filed in Masters" in render_text(report)
    assert "      tags: He-Man" in render_text(report)
    (entry,) = json.loads(render_json(report))["pack_sets"]
    assert entry["category"] == "Masters"
    assert entry["tags"] == ["He-Man"]
    assert entry["destination"].endswith("/Masters/Skellion")


def test_the_pack_sets_section_says_what_a_held_set_is_waiting_for(tmp_path):
    _cfg, report = _grouped(tmp_path, second_member=False)

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    assert "Held: A pack set must contain at least two packs." in html


def test_a_held_download_says_why_in_its_description_and_nowhere_else(tmp_path):
    """The issue is *Incomplete pack set*, the Description says the
    case, and the note in brackets and the line under the box are gone -
    the box names the set."""
    _cfg, report = _grouped(tmp_path, second_member=False)

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    attention = html.split("<h4>Attention required", 1)[1].split("</table>", 1)[0]
    assert "Incomplete pack set" in attention
    assert "A pack set must contain at least two packs." in attention
    assert "held for the pack set" not in html
    assert "needs at least two archives" not in html
    assert "held: " not in html
    assert pack_set_notes(report) == {}


def _set_with_a_stuck_member(tmp_path, *, archives=2):
    """A set holding something that can never become a pack.

    `notes.log` rather than an image on purpose: an image is a cover and
    joins the pack, so it would stop being a blocker the moment that
    lands. What is being tested here is the wording for a member that
    really is stuck, which this one stays.
    """
    cfg = _config(tmp_path)
    for n in range(archives):
        _make_zip(cfg.stl_dl_path / f"Skellion {n}.zip", {"model.stl": b"solid"})
    (cfg.stl_dl_path / "notes.log").write_bytes(b"a log file")
    ids = {up.unit.display_name: up.unit.unit_id for up in run_dry_run(cfg).unit_plans}
    for name in [f"Skellion {n}" for n in range(archives)] + ["notes.log"]:
        pack_sets.set_for(cfg.config_path, unit_id=ids[name], name="Skellion", source_name=name)
    return cfg, run_dry_run(cfg), ids


def _said_to(report, unit_id):
    """Why the report's one set is held, as the row of `unit_id` says it."""
    (plan,) = report.pack_sets
    return pack_set_hold_sentences(plan, unit_id)


def test_a_blocking_member_is_never_told_it_is_waiting_for_itself(tmp_path):
    """The note must not be a statement about the SET rendered under
    every member's box: the one that IS the blocker would name itself,
    and its siblings the same file - rows that read as if they were
    blocking each other."""
    _cfg, report, ids = _set_with_a_stuck_member(tmp_path)

    mine = _said_to(report, ids["notes.log"])

    assert mine == "This file cannot be in a pack set: Unrecognized item."
    assert "notes.log" not in mine


def test_a_sibling_is_told_which_file_and_why(tmp_path):
    """The reason was in the sets section all along and not in the cell,
    so "waiting for notes.log" left nothing to act on."""
    _cfg, report, ids = _set_with_a_stuck_member(tmp_path)

    assert _said_to(report, ids["Skellion 0"]) == "notes.log cannot be in a pack set: Unrecognized item."


def test_a_set_that_is_both_short_and_blocked_says_both(tmp_path):
    """The lone message used to be an `elif` behind the blocked one, so a
    set whose only member was also its blocker was told to wait for a
    file that was already there and never told the set was short - the
    real `prototype … .jpg` case."""
    _cfg, report, ids = _set_with_a_stuck_member(tmp_path, archives=0)

    assert _said_to(report, ids["notes.log"]) == (
        "This file cannot be in a pack set: Unrecognized item. A pack set must contain at least two packs."
    )


def test_a_member_that_really_is_late_is_still_waited_for(tmp_path):
    """The other half of the same rule: "waiting for" is the right word
    when waiting is the right thing to do, so the change must not turn
    every hold into a refusal."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Skellion Bust.zip", {"model.stl": b"solid"})
    # A volume whose earlier parts have not arrived yet.
    (cfg.stl_dl_path / "Skellion Renders.part09.rar").write_bytes(b"x" * 10)
    ids = {up.unit.display_name: up.unit.unit_id for up in run_dry_run(cfg).unit_plans}
    for name in ("Skellion Bust", "Skellion Renders"):
        pack_sets.set_for(cfg.config_path, unit_id=ids[name], name="Skellion", source_name=name)
    report = run_dry_run(cfg)

    assert _said_to(report, ids["Skellion Bust"]) == (
        "Waiting for Skellion Renders: Missing volume."
    )
    assert _said_to(report, ids["Skellion Renders"]) == (
        "The set is waiting for this download: Missing volume."
    )
    # The member the set waits for says so after its own reason.
    html = render_dry_run_html(report, editable=True, csrf_token="t")
    assert "The set is waiting for this download: Missing volume." in html


def test_the_sets_section_names_every_blocker_and_the_short_count(tmp_path):
    """A row names two blockers and counts the rest; the section is a
    table row of its own and has room for all of them."""
    _cfg, report, _ids = _set_with_a_stuck_member(tmp_path, archives=0)

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    assert (
        "Held: notes.log cannot be in a pack set: Unrecognized item. A pack set must contain at least two packs."
    ) in html


def test_a_report_with_no_pack_sets_shows_no_section_but_keeps_the_target(tmp_path):
    """The container is what an out-of-band swap replaces and what every
    Pack set box's datalist lives in, so it is always there - the heading
    is not."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "alone.zip", {"model.stl": b"solid"})

    html = render_dry_run_html(run_dry_run(cfg), editable=True, csrf_token="t")

    assert 'id="pack-sets"' in html
    assert 'id="pack-set-names"' in html
    assert "<h4>Pack sets" not in html


def test_the_pack_set_column_only_exists_where_it_can_be_used(tmp_path):
    """The stored, uneditable copy of a report shows what the scan found
    and has no forms in it."""
    _cfg, report = _grouped(tmp_path)

    editable = render_dry_run_html(report, editable=True, csrf_token="t")
    plain = render_dry_run_html(report)

    assert "<th>Pack set</th>" in editable
    assert 'name="pack_set"' in editable
    assert "<th>Pack set</th>" not in plain
    assert 'name="pack_set"' not in plain
    # The section itself is information, not a form, so it stays.
    assert "Pack sets (1)" in plain


def test_the_text_report_lists_pack_sets_for_the_cli(tmp_path):
    _cfg, report = _grouped(tmp_path)

    text = render_text(report)

    assert "--- Pack sets ---" in text
    assert "Skellion (2 archives): ready" in text


def test_the_run_report_says_which_packs_were_built(tmp_path):
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Skellion Bust.zip", {"model.stl": b"solid"})
    _make_zip(cfg.stl_dl_path / "Skellion Renders.zip", {"render.jpg": b"jpeg"})
    ids = {up.unit.display_name: up.unit.unit_id for up in run_dry_run(cfg).unit_plans}
    for name, unit_id in ids.items():
        pack_sets.set_for(cfg.config_path, unit_id=unit_id, name="Skellion", source_name=name)

    report = run_batch(cfg)

    html = render_run_report_html(report)
    assert "Pack sets (1)" in html
    assert "Built at" in html
    text = render_run_report_text(report)
    assert "Skellion: built (2 pack(s))" in text


# --- the Cover column (the picture that arrived beside the archive) ---


def _with_a_sidecar(tmp_path):
    """One archive whose name says nothing, with its picture beside it -
    which is the shape the column exists for."""
    from PIL import Image

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "向日葵笔壳_stls.zip", {"model.stl": b"solid"})
    Image.new("RGB", (600, 400), (200, 60, 60)).save(cfg.stl_dl_path / "向日葵笔壳_stls.jpg")
    _make_zip(cfg.stl_dl_path / "no_picture.zip", {"model.stl": b"solid too"})
    return cfg, run_dry_run(cfg)


def test_the_cover_column_shows_the_picture_that_arrived_with_the_archive(tmp_path):
    cfg, report = _with_a_sidecar(tmp_path)
    unit_id = next(up.unit.unit_id for up in report.unit_plans if "向日葵" in up.unit.display_name)

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    assert "<tr><th></th><th>Cover</th><th></th><th>Pack name</th>" in html
    assert f'<img src="/admin/import/units/{unit_id}/cover?size=thumb"' in html
    # The hover panel every other thumbnail on the site uses, at the size
    # it is actually looked at.
    assert f'data-preview="/admin/import/units/{unit_id}/cover?size=full"' in html


def test_the_cover_cell_carries_no_native_tooltip(tmp_path):
    """Reported: the cell opened the floating panel on a dwell AND carried
    a `title`, so the browser drew its own tooltip over the enlarged
    picture - two tooltips fighting for one hover, one of them useful. The
    filename lives on the File cell, whose whole job it is."""
    _cfg, report = _with_a_sidecar(tmp_path)

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    # The cell that HAS a picture - the em-dash cell for a unit with none
    # keeps its title, which explains the dash and has no panel to fight.
    start = html.index("data-preview=")
    cell = html[start : html.index("</td>", start)]
    assert "title=" not in cell, cell


def test_the_reset_button_is_marked_so_it_can_sit_inside_the_box(tmp_path):
    """The reset button, which appears only on a row somebody has
    renamed, is inside the box's right edge, and the Pack name and Pack
    set columns reserve only their own padding.

    The class is what the stylesheet positions, and it has to be on the
    FORM's button rather than the form: `.name-cell-form` is
    `display: contents`, so a `position` on the form is silently a no-op
    and the button lays out 44px past the end of the box, under the next
    column's input.
    """
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    report = run_dry_run(cfg)
    unit_id = report.unit_plans[0].unit.unit_id
    name_overrides.set_name(
        cfg.config_path, unit_id=unit_id, name="Hand Set", source_name="Dragon"
    )
    report = run_dry_run(cfg)

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    assert 'class="name-cell-form name-cell-reset-form"' in html
    assert 'class="name-cell-reset"' in html
    # The class the box uses to leave room for it, set by the same
    # condition - so a box with no button loses no width.
    assert "is-hand-set" in html


def test_a_row_nobody_renamed_has_no_reset_button_to_make_room_for(tmp_path):
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    report = run_dry_run(cfg)

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    assert "name-cell-reset" not in html
    assert "is-hand-set" not in html


# --- the two icon columns that replaced Type and Original ------------
#
# The type and the original file name are read once per row at most -
# neither bearing on the two decisions this table exists for.


def test_a_single_archive_gets_a_crate_with_one_volume_on_it(tmp_path):
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    report = run_dry_run(cfg)

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    assert 'class="type-icon is-archive"' in html
    assert 'title="Archive, 1 volume"' in html
    assert '<span class="type-count">1</span>' in html


def test_a_multipart_set_counts_its_volumes(tmp_path):
    """The one part of this icon that is information rather than
    decoration: a set cannot be extracted until every volume is there,
    so the number is the cue to check that they are."""
    cfg = _config(tmp_path)
    for part in (1, 2, 3):
        _make_zip(cfg.stl_dl_path / f"Hornboy.part{part}.rar", {"model.stl": b"solid"})
    report = run_dry_run(cfg)

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    assert 'title="Archive, 3 volumes"' in html
    assert '<span class="type-count">3</span>' in html


def _binary_stl(triangles: int = 2) -> bytes:
    """A real binary STL: 80 free-form header bytes, the triangle count,
    then 50 bytes each. Whole, or planning/completeness.py parks it as a
    file that has not finished arriving and it never reaches the table."""
    import struct

    return b"x" * 80 + struct.pack("<I", triangles) + b"\0" * (50 * triangles)


def test_an_stl_gets_a_green_cube_and_a_3mf_an_orange_one(tmp_path):
    """Two formats with a hue of their own. The colour is a class, so
    the SVG is one shape drawn in currentColor rather than two files."""
    cfg = _config(tmp_path)
    (cfg.stl_dl_path / "loose.stl").write_bytes(_binary_stl())
    _make_zip(cfg.stl_dl_path / "other.3mf", {"3D/3dmodel.model": b"<model/>"})
    report = run_dry_run(cfg)

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    assert 'class="type-icon is-stl"' in html
    assert 'title="STL file(s)"' in html
    assert 'class="type-icon is-3mf"' in html
    assert 'title="3MF file(s)"' in html


def test_another_model_format_is_the_same_cube_quieter(tmp_path):
    """A sixth hue for `.obj` would make the two that mean something
    harder to spot."""
    cfg = _config(tmp_path)
    (cfg.stl_dl_path / "thing.obj").write_bytes(b"v 0 0 0\nf 1 1 1\n" * 50)
    report = run_dry_run(cfg)

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    assert 'class="type-icon is-other-model"' in html
    assert 'title="OBJ file(s)"' in html


def test_the_original_filename_is_one_hover_away(tmp_path):
    """It is still what an operator checks when a name looks wrong, so
    it is behind an icon rather than gone."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Dragon @Print3DHouse.zip", {"model.stl": b"solid"})
    report = run_dry_run(cfg)

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    assert 'class="file-icon" title="Dragon @Print3DHouse.zip"' in html
    assert 'aria-label="Original filename: Dragon @Print3DHouse.zip"' in html
    # Reachable without a pointer: a tooltip nothing can open is not a
    # replacement for a column.
    assert 'tabindex="0"' in html


def test_the_type_and_original_columns_are_gone(tmp_path):
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    report = run_dry_run(cfg)

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    # Scoped to the planned table,.
    planned = html[html.index("report-table-planned") :]
    assert "<th>Type</th>" not in planned
    assert "<th>Original</th>" not in planned
    assert "<th>Renamed</th>" not in planned
    assert "<th>Pack name</th>" in planned


def test_both_icon_columns_are_there_without_a_server(tmp_path):
    """Unlike Cover they are plain markup, so an HTML report written to a
    file keeps them - and with Original gone it is the only place the
    source filename still appears."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    report = run_dry_run(cfg)

    html = render_dry_run_html(report)

    assert 'class="type-icon is-archive"' in html
    assert 'class="file-icon" title="Dragon.zip"' in html
    assert "col-cover" not in html


# --- the Category column (planning/pack_categories.py) ---------------


def _categorised(tmp_path, category=None):
    from omnichest3d.planning import pack_categories

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    report = run_dry_run(cfg)
    if category:
        pack_categories.set_for(
            cfg.config_path,
            unit_id=report.unit_plans[0].unit.unit_id,
            category=category,
            source_name="Dragon",
        )
        report = run_dry_run(cfg)
    return cfg, report


def test_pack_set_is_the_last_editable_column(tmp_path):
    """Asked: Category and Tags are filled in for most archives, a pack
    set only for the few that are one product in several downloads - so it
    goes after them, headings and grid alike."""
    _cfg, report = _categorised(tmp_path)

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    assert "<th>Pack name</th><th>Category</th><th>Tech</th><th>Tags</th><th>Pack set</th>" in html
    assert (
        '<col class="col-renamed"><col class="col-category"><col class="col-tech"><col class="col-tags">'
        '<col class="col-pack-set">' in html
    )
    row = next(r for r in html.split("<tr>") if 'class="category-col"' in r)
    assert row.index('class="category-col"') < row.index('class="tags-col"') < row.index('class="pack-set-col"')


def test_an_untouched_row_shows_unsorted_as_the_placeholder(tmp_path):
    """"Pre-filled with _UNSORTED", read as a placeholder: a browser
    filters a datalist by the text already in the box, so a VALUE of
    _UNSORTED would hide every other category until somebody cleared it."""
    _cfg, report = _categorised(tmp_path)

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    assert 'name="category" class="name-cell-input" value="" placeholder="_UNSORTED"' in html
    assert "is-chosen" not in html


def test_a_chosen_category_is_a_real_value_and_stands_out(tmp_path):
    _cfg, report = _categorised(tmp_path, "Fantasy")

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    assert 'class="name-cell-input is-chosen" value="Fantasy"' in html


def test_the_category_list_offers_unsorted_first_then_the_library(tmp_path):
    """_UNSORTED first because picking it is how a choice is taken back,
    so every box needs it whatever the library holds."""
    _cfg, report = _categorised(tmp_path)

    html = render_dry_run_html(
        report,
        editable=True,
        csrf_token="t",
        category_vocabulary=["Animals", "_UNSORTED", "Fantasy"],
    )

    start = html.index(f'<datalist id="{CATEGORY_DATALIST_ID}">')
    datalist = html[start : html.index("</datalist>", start)]
    assert datalist.index("_UNSORTED") < datalist.index("Animals") < datalist.index("Fantasy")
    assert datalist.count("_UNSORTED") == 1


def test_a_pack_set_member_is_told_where_its_set_goes_instead(tmp_path):
    """A box there would take a choice and not honour it. Two members,
    because a set of one is held and its archive is not in the planned
    table at all."""
    cfg, report = _categorised(tmp_path, "Fantasy")
    _make_zip(cfg.stl_dl_path / "Dragon Renders.zip", {"model.stl": b"solid too"})
    for up in run_dry_run(cfg).unit_plans:
        pack_sets.set_for(
            cfg.config_path, unit_id=up.unit.unit_id, name="Dragons", source_name="x"
        )
    report = run_dry_run(cfg)
    assert all(up.outcome.value == "planned" for up in report.unit_plans)

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    assert "with its pack set" in html
    # The one Category box left is the set's own, on its row.
    assert html.count('name="category"') == 1
    assert 'action="/admin/import/pack-sets/category"' in html
    assert re.search(r'action="/admin/import/units/[^"]+/category"', html) is None


def test_a_cover_says_what_to_do_when_its_picture_will_not_load(tmp_path):
    """Reported: a picture the server could not send blinked open and
    shut. The cell carries the placeholder the panel shows until the
    server's own reason arrives - neutral, because "press Pre-check" was
    the wrong advice for a file that cannot be drawn."""
    from PIL import Image

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    Image.new("RGB", (40, 30), (200, 60, 60)).save(cfg.stl_dl_path / "Dragon.jpg")

    html = render_dry_run_html(run_dry_run(cfg), editable=True, csrf_token="t")

    assert 'data-preview-missing="Picture not available."' in html


def test_only_the_editable_report_names_its_pre_check(tmp_path):
    """The stored copy is the fallback the panel shows when the pre-check
    is gone; it has no forms and nothing to ask about."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    report = run_dry_run(cfg)

    assert "data-precheck=" in render_dry_run_html(report, editable=True, csrf_token="t")
    assert "data-precheck=" not in render_dry_run_html(report)
    assert "precheck-gone" not in render_dry_run_html(report)


def test_the_category_column_is_the_webuis_only(tmp_path):
    _cfg, report = _categorised(tmp_path, "Fantasy")

    html = render_dry_run_html(report)

    assert "<th>Category</th>" not in html
    assert "--category-w: 0rem" in html


def test_the_category_column_is_paid_for_in_the_min_width_sum(tmp_path):
    """The column's width arrives whole as --category-w, and the <col> and
    the min-width sum both read it."""
    _cfg, report = _categorised(tmp_path)

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    # 2.6rem: the cell's padding, plus room for the dropdown arrow Chrome
    # reserves inside an <input list> - without it the placeholder was
    # clipped to "_UNSORTEC" on the first live screenshot.
    assert "--category-ch: 13; --category-w: calc(13 * 0.58em + 2.6rem)" in html


def test_a_long_category_in_use_widens_the_column(tmp_path):
    _cfg, report = _categorised(tmp_path, "Chibi and Funko Models")

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    assert f"--category-ch: {len('Chibi and Funko Models')};" in html


# --- the Tags column (planning/pack_tags.py) -------------------------


def _tagged(tmp_path, *names):
    """One planned unit carrying the tags given."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Dragon.zip", {"model.stl": b"solid"})
    report = run_dry_run(cfg)
    unit_id = report.unit_plans[0].unit.unit_id
    for name in names:
        pack_tags.add(cfg.config_path, unit_id=unit_id, name=name, source_name="Dragon.zip")
    return cfg, run_dry_run(cfg)


def test_the_tags_column_shows_the_chips_and_a_box_to_add_another(tmp_path):
    _cfg, report = _tagged(tmp_path, "Gambrel", "Dragon")

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    assert "<th>Tags</th>" in html
    assert html.count('class="tag-chip"') == 2
    assert ">Gambrel<" in html and ">Dragon<" in html
    assert 'placeholder="Add tags"' in html


def test_the_tags_column_is_the_webuis_only(tmp_path):
    """Every chip is a form and the box posts. An HTML report written to
    a file has no server behind it, so both would be furniture."""
    _cfg, report = _tagged(tmp_path, "Gambrel")

    html = render_dry_run_html(report)

    assert "<th>Tags</th>" not in html
    assert "col-tags" not in html
    assert "/tags" not in html


def test_a_unit_with_no_tags_still_gets_the_box(tmp_path):
    """Unlike the Notes marker, an empty Tags cell is not a dead end -
    the box is how the first one is added."""
    _cfg, report = _tagged(tmp_path)

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    assert 'class="tag-chip"' not in html
    assert 'placeholder="Add tags"' in html


def test_the_vocabulary_is_offered_once_rather_than_per_cell(tmp_path):
    """150 rows must not each carry a copy of the library's whole tag
    list."""
    _cfg, report = _tagged(tmp_path, "Gambrel")

    html = render_dry_run_html(
        report, editable=True, csrf_token="t", tag_vocabulary=["Dragon", "Star Wars"]
    )

    # This one, the pack sets' and the categories' - one each, however
    # many rows point at them.
    assert html.count("<datalist id=") == 3
    assert html.count('<option value="Star Wars">') == 1
    assert f'list="{TAGS_DATALIST_ID}"' in html


def test_a_tag_name_is_escaped_everywhere_it_appears(tmp_path):
    """It reaches the chip, the hidden field that removes it, and two
    aria-labels."""
    _cfg, report = _tagged(tmp_path, "Dragon & <b>Co</b>")

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    assert "<b>Co</b>" not in html
    assert "Dragon &amp; &lt;b&gt;Co&lt;/b&gt;" in html


def test_the_tags_column_is_paid_for_in_the_min_width_sum(tmp_path):
    """A column narrowed on screen while still reserved in the sum just
    hands its width to its neighbours, and one added to the grid without
    being counted takes width from them."""
    _cfg, report = _tagged(tmp_path, "Gambrel")

    editable = render_dry_run_html(report, editable=True, csrf_token="t")
    plain = render_dry_run_html(report)

    assert "--tags-w: 14rem" in editable
    assert "--tags-w: 0rem" in plain


# --- the Notes column is a marker, not a paragraph -------------------
#
# Measured over real downloads: joined notes ran to 147 characters,
# median 77, and every row spent its first note on "cover image: <the
# whole filename>". Under `table-layout: fixed` this is the one <col>
# with no width of its own, so that text was setting the width of the
# whole grid - and the pre-check is about to need room for a Category
# and a Tags column. The cover note itself is gone.


def test_the_notes_column_is_a_marker_that_opens_its_own_text(tmp_path):
    cfg = _config(tmp_path)
    # A note: the marketing string the naming chain strips.
    _make_zip(cfg.stl_dl_path / "Dragon @Print3DHouse.zip", {"model.stl": b"solid"})
    report = run_dry_run(cfg)
    assert report.unit_plans[0].notes, "this fixture is only useful while the unit has a note"

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    assert '<button type="button" class="note-link" aria-expanded="false">' in html
    # The text is in the page, in a hidden sibling - not in an attribute
    # and not fetched, so escaping is ordinary and the note cannot
    # outlive the report it belongs to.
    assert '<div class="note-body" hidden><ul><li>Removed from the name: “@Print3DHouse”.' in html
    # …and NOT loose in the cell, which is the whole point.
    assert "<td>Removed from the name" not in html


def test_several_notes_are_a_list_and_are_counted(tmp_path):
    """A joined string would put the widest thing on the page back in the
    cell the moment two notes appeared."""
    cfg = _config(tmp_path)
    # Two notes: the marketing string the naming chain strips, and one
    # more, as a library comparison would add.
    _make_zip(cfg.stl_dl_path / "Dragon @Print3DHouse.zip", {"model.stl": b"solid"})
    report = run_dry_run(cfg)
    plan = report.unit_plans[0]
    plan.notes.append("1 empty file(s) hold nothing to compare")
    assert len(plan.notes) == 2, plan.notes

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    planned = html.split('id="planned-units"', 1)[1]
    assert ">2 notes</button>" in planned
    assert planned.count("<li>") == 2


def test_a_unit_with_no_notes_gets_a_dash_rather_than_an_empty_marker(tmp_path):
    """A marker that opens nothing is worse than no marker: it invites a
    click that does not answer."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "plain.zip", {"model.stl": b"solid"})
    report = run_dry_run(cfg)
    assert report.unit_plans[0].notes == []

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    assert '<span class="no-notes"></span>' in html
    # The planned tables' only; the Summary's Dataset items row has its
    # kinds as notes.
    assert "note-link" not in html.split('id="planned-units"', 1)[1]


def test_a_note_is_escaped_inside_the_panel(tmp_path):
    """The notes carry filenames - the filler a download holds, the names
    the library has - and a filename is the one string on this page a
    vendor chooses."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "quote.zip", {"model.stl": b"solid"})
    report = run_dry_run(cfg)
    report.unit_plans[0].notes.append("filler: quote<i>.stl")

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    assert "<li>filler: quote&lt;i&gt;.stl</li>" in html
    assert "<i>" not in html


def test_a_unit_with_no_picture_beside_it_gets_the_dash(tmp_path):
    _cfg, report = _with_a_sidecar(tmp_path)
    plain = next(up for up in report.unit_plans if up.unit.display_name == "no_picture")

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    assert f"/admin/import/units/{plain.unit.unit_id}/cover" not in html
    assert 'title="No picture arrived with this download"' in html


_TRIANGLE_STL = (
    b"solid t\nfacet normal 0 0 1\n outer loop\n  vertex 0 0 0\n  vertex 1 0 0\n  vertex 0 1 0\n"
    b" endloop\nendfacet\nendsolid t\n"
)


def _loose_models(tmp_path):
    """TOM.3mf beside TOM.jpg, as a loose STL beside its picture, and
    one loose STL with none."""
    from PIL import Image

    cfg = _config(tmp_path)
    (cfg.stl_dl_path / "Dragon.stl").write_bytes(_TRIANGLE_STL)
    Image.new("RGB", (600, 400), (60, 120, 200)).save(cfg.stl_dl_path / "Dragon.jpg")
    (cfg.stl_dl_path / "Lone.stl").write_bytes(_TRIANGLE_STL)
    report = run_dry_run(cfg)
    return cfg, {up.unit.display_name: up for up in report.unit_plans}, report


def test_a_loose_model_shows_the_picture_it_was_downloaded_with(tmp_path):
    """The picture is one of the download's own files, and the column
    read only pictures paired beside an archive, so it said *No picture
    arrived with this archive* of a `.3mf` whose picture sat beside it."""
    cfg, units, report = _loose_models(tmp_path)
    dragon, lone = units["Dragon"], units["Lone"]
    assert dragon.unit.kind is IntakeKind.LOOSE_FILE_GROUP
    assert {f.path.name for f in dragon.unit.sources} == {"Dragon.stl", "Dragon.jpg"}

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    assert picture_of(dragon).path == cfg.stl_dl_path / "Dragon.jpg"
    assert f'<img src="/admin/import/units/{dragon.unit.unit_id}/cover?size=thumb"' in html
    assert picture_of(lone) is None
    assert f"/admin/import/units/{lone.unit.unit_id}/cover" not in html
    assert 'title="No picture arrived with this download"' in html


def test_a_loose_models_still_comes_before_its_clip(tmp_path):
    """As for an archive: the still is instant and the same shoot."""
    from PIL import Image

    cfg = _config(tmp_path)
    (cfg.stl_dl_path / "Dragon.stl").write_bytes(_TRIANGLE_STL)
    (cfg.stl_dl_path / "Dragon.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
    Image.new("RGB", (60, 40)).save(cfg.stl_dl_path / "Dragon.png")
    dragon = next(up for up in run_dry_run(cfg).unit_plans if up.unit.display_name == "Dragon")

    assert picture_of(dragon).path.name == "Dragon.png"
    (cfg.stl_dl_path / "Dragon.png").unlink()
    dragon = next(up for up in run_dry_run(cfg).unit_plans if up.unit.display_name == "Dragon")
    assert picture_of(dragon).path.name == "Dragon.mp4"


def test_the_cover_column_is_the_webuis_only(tmp_path):
    """An HTML report written to a file has no server behind it, so a
    picture URL in one would be a broken image for as long as the file
    exists."""
    _cfg, report = _with_a_sidecar(tmp_path)

    html = render_dry_run_html(report)

    assert "<th>Cover</th>" not in html
    assert "/cover?size=" not in html
    assert "col-cover" not in html


def _attention_required(html):
    start = html.index("<h4>Attention required")
    return html[start:html.index("</table>", start)]


def test_attention_required_shows_a_lone_picture_between_item_and_reasons(tmp_path):
    """Asked, about a photo in stl_dl that belonged to no pack: the row is
    judged by looking at it. A row with nothing to show has the dash, and
    says why."""
    from PIL import Image

    cfg = _config(tmp_path)
    Image.new("RGB", (60, 40), (40, 60, 200)).save(cfg.stl_dl_path / "photo.jpg")
    (cfg.stl_dl_path / "readme.txt").write_text("hello")
    report = run_dry_run(cfg)
    photo = next(up for up in report.unit_plans if up.unit.display_name == "photo.jpg")

    section = _attention_required(render_dry_run_html(report, editable=True, csrf_token="t"))

    assert "<tr><th>Item</th><th>Picture</th><th>Issue</th>" in section
    assert f'<img src="/admin/import/units/{photo.unit.unit_id}/cover?size=thumb"' in section
    assert 'title="Not a picture"' in section


def test_attention_required_has_no_picture_column_with_nothing_to_show(tmp_path):
    cfg = _config(tmp_path)
    (cfg.stl_dl_path / "readme.txt").write_text("hello")
    report = run_dry_run(cfg)

    section = _attention_required(render_dry_run_html(report, editable=True, csrf_token="t"))

    assert "<th>Picture</th>" not in section
    assert "<tr><th>Item</th><th>Issue</th>" in section


def test_attention_required_s_picture_is_the_webuis_only(tmp_path):
    from PIL import Image

    cfg = _config(tmp_path)
    Image.new("RGB", (60, 40), (40, 60, 200)).save(cfg.stl_dl_path / "photo.jpg")
    report = run_dry_run(cfg)

    html = render_dry_run_html(report)

    assert "<th>Picture</th>" not in html
    assert "/cover?size=" not in html
    assert "Delete now" not in html


def test_the_cover_column_carries_its_width_to_both_tables(tmp_path):
    """The width rides on the scroll box as a custom property, so the
    <col> and both min-widths read one number - and a report without the
    column contributes nothing rather than being subtracted twice."""
    _cfg, report = _grouped(tmp_path)

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    # One declaration now, not two: the pack-sets table stopped sharing
    # this grid and no longer keeps a gap for a column it has no picture
    # for.
    assert html.count("--cover-w: 4rem") == 1
    assert "--cover-w: 0rem" not in html
    # Stated rather than left to the stylesheet's fallback, so a report
    # with no Cover column says so in its own markup.
    assert render_dry_run_html(report).count("--cover-w: 0rem") == 1


def test_a_unit_whose_only_picture_is_a_video_still_gets_a_cover(tmp_path, make_video):
    """A turntable clip is what some vendors ship instead of a still, and
    a frame of it is what that pack's cover will be once it exists."""
    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Turntable Only.zip", {"model.stl": b"solid"})
    make_video(cfg.stl_dl_path / "Turntable Only.mp4")
    report = run_dry_run(cfg)
    unit = next(up.unit for up in report.unit_plans if up.unit.display_name == "Turntable Only")
    assert unit.cover_images == () and unit.cover_videos

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    assert f'<img src="/admin/import/units/{unit.unit_id}/cover?size=thumb"' in html
    assert f'data-preview="/admin/import/units/{unit.unit_id}/cover?size=full"' in html


def test_the_still_wins_when_a_unit_has_both(tmp_path, make_video):
    """Instant, and the same shoot - the row is not where a decode is
    worth paying for twice."""
    from PIL import Image

    cfg = _config(tmp_path)
    _make_zip(cfg.stl_dl_path / "Both.zip", {"model.stl": b"solid"})
    Image.new("RGB", (400, 300), (10, 120, 10)).save(cfg.stl_dl_path / "Both.jpg")
    make_video(cfg.stl_dl_path / "Both.mp4")
    report = run_dry_run(cfg)
    unit = next(up.unit for up in report.unit_plans if up.unit.display_name == "Both")
    assert unit.cover_images and unit.cover_videos

    html = render_dry_run_html(report, editable=True, csrf_token="t")

    # The still is what the Cover cell serves, which is now visible only
    # in the URL it points at - the cell carries no `title` any more.
    assert f'data-preview="/admin/import/units/{unit.unit_id}/cover?size=full"' in html
    assert "cover?size=thumb" in html
