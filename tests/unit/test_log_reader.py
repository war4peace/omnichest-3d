"""Tests for webui/log_reader.py - the parsing behind the Logs page.

Every fixture here is a shape taken from the real `server.log` this was
built against (1.4 MB, 18,010 lines, two formats, real tracebacks), not
an invented one: the three things that decided the module's design were
all things that file does.
"""

from omnichest3d.webui import log_reader

_MODERN = (
    "2026-09-09 15:02:14,334 INFO     omnichest3d.execution.thumbnailing: "
    "thumbnail backfill skipped 339 of 375 models: 328 not a model, 11 no embedded preview\n"
)
_ACCESS = (
    "2026-09-09 15:02:16,624 INFO     uvicorn.access: "
    '192.0.2.90:8635 - "GET /admin/thumbnails/backfill/status HTTP/1.1" 200\n'
)
_LEGACY = "INFO:     Application startup complete.\n"
_LEGACY_ACCESS = 'INFO:     192.0.2.90:53201 - "GET /admin/import HTTP/1.1" 200 OK\n'


def _log(tmp_path, text, name="server.log"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _read(tmp_path, text, **kwargs):
    return log_reader.read_entries(log_reader.rotated_paths(_log(tmp_path, text)), **kwargs)


def test_a_modern_line_parses_into_its_four_fields(tmp_path):
    (entry,) = _read(tmp_path, _MODERN).entries

    assert entry.timestamp == "2026-09-09 15:02:14,334"
    assert entry.level == "INFO"
    assert entry.logger == "omnichest3d.execution.thumbnailing"
    assert entry.message.startswith("thumbnail backfill skipped 339 of 375 models")
    assert entry.extra_lines == ()
    # The prefix is on every line this tool writes, so it distinguishes
    # nothing; uvicorn's is left whole because there it is the only
    # thing saying the line is not ours.
    assert entry.short_logger == "execution.thumbnailing"


def test_uvicorn_error_is_shown_as_uvicorn_and_still_found_by_its_real_name(tmp_path):
    """A line of an old log, which does not say `uvicorn` itself
    (test_logging_setup.py). The source column must not read "error" for
    "Application startup complete."; the search finds what the file says.
    `uvicorn.access` is an accurate name and stays whole."""
    text = (
        "2026-09-16 18:33:59,737 INFO     uvicorn.error: Application startup complete.\n"
        '2026-09-16 18:34:02,269 INFO     uvicorn.access: 192.0.2.90:38266 - "GET /admin/import HTTP/1.1" 200\n'
    )

    access, startup = _read(tmp_path, text, include_http=True).entries

    assert startup.logger == "uvicorn.error"
    assert startup.short_logger == "uvicorn"
    assert access.short_logger == "uvicorn.access"
    (found,) = _read(tmp_path, text, query="uvicorn.error").entries
    assert found.message == "Application startup complete."


def test_a_traceback_folds_into_the_entry_that_introduced_it(tmp_path):
    """The live file's largest real one runs to 126 lines. Rendered as
    126 rows with no time, no level and no logger, they are 126
    mysteries; attached to the ERROR that raised them they are one."""
    text = (
        "2026-08-28 06:33:38,381 ERROR    omnichest3d.webui.pipeline_jobs: pipeline job failed\n"
        "Traceback (most recent call last):\n"
        '  File "/opt/omnichest-3d/omnichest3d/webui/pipeline_jobs.py", line 84, in worker\n'
        "    summary = target()\n"
        "MemoryError: Unable to allocate 17.8 GiB\n"
    ) + _MODERN

    entries = _read(tmp_path, text, min_level="DEBUG").entries

    assert len(entries) == 2  # newest first
    failure = entries[1]
    assert failure.level == "ERROR"
    assert failure.message == "pipeline job failed"
    assert len(failure.extra_lines) == 4
    assert failure.extra_lines[0] == "Traceback (most recent call last):"
    assert failure.extra_lines[-1] == "MemoryError: Unable to allocate 17.8 GiB"


def test_a_pre_36_uvicorn_line_is_an_entry_not_a_continuation(tmp_path):
    """An old log holds lines with no timestamp. Folded into the entry
    above them, the whole old region of the file would become one row."""
    entries = _read(tmp_path, _MODERN + _LEGACY + _LEGACY, min_level="DEBUG").entries

    assert len(entries) == 3
    assert entries[0].level == "INFO"
    assert entries[0].timestamp == ""  # it genuinely had none
    assert entries[0].logger == ""
    assert entries[0].message == "Application startup complete."
    assert entries[0].extra_lines == ()
    assert entries[2].logger == "omnichest3d.execution.thumbnailing"


def test_http_lines_are_hidden_by_default_and_shown_on_request(tmp_path):
    """1,735 of 1,907 entries in one log are the job panel polling
    itself. Shown by default, they are the page."""
    text = _MODERN + _ACCESS * 5

    assert len(_read(tmp_path, text).entries) == 1
    assert len(_read(tmp_path, text, include_http=True).entries) == 6


def test_a_legacy_access_line_is_recognised_by_its_shape(tmp_path):
    """It has no logger name to go on - the old formatter wrote none -
    so the filter has to read the request out of the message itself."""
    assert _read(tmp_path, _LEGACY_ACCESS).entries == ()
    assert len(_read(tmp_path, _LEGACY_ACCESS, include_http=True).entries) == 1


def test_the_level_filter_is_a_floor_not_an_equality(tmp_path):
    text = (
        "2026-09-09 10:00:00,000 DEBUG    omnichest3d.a: quiet\n"
        "2026-09-09 10:00:01,000 INFO     omnichest3d.b: ordinary\n"
        "2026-09-09 10:00:02,000 WARNING  omnichest3d.c: careful\n"
        "2026-09-09 10:00:03,000 ERROR    omnichest3d.d: wrong\n"
    )

    assert [e.level for e in _read(tmp_path, text, min_level="DEBUG").entries] == [
        "ERROR",
        "WARNING",
        "INFO",
        "DEBUG",
    ]
    assert [e.level for e in _read(tmp_path, text, min_level="WARNING").entries] == ["ERROR", "WARNING"]


def test_an_unreadable_level_is_kept_rather_than_dropped(tmp_path):
    """Ranked as INFO: the default view keeps it, and only somebody who
    has deliberately narrowed to WARNING+ stops seeing it. Hiding a line
    because its level did not parse is the one thing a log viewer must
    not do quietly."""
    text = "2026-09-09 10:00:00,000 NOTICE   omnichest3d.a: something\n"

    assert len(_read(tmp_path, text).entries) == 1
    assert _read(tmp_path, text, min_level="WARNING").entries == ()


def test_the_search_looks_inside_the_traceback(tmp_path):
    """An operator hunting "MemoryError" is looking for the line that
    says it, which is inside the extra lines and never in the message
    that introduces them."""
    text = (
        "2026-08-28 06:33:38,381 ERROR    omnichest3d.webui.pipeline_jobs: pipeline job failed\n"
        "MemoryError: Unable to allocate 17.8 GiB\n"
    )

    assert len(_read(tmp_path, text, query="memoryerror").entries) == 1
    assert len(_read(tmp_path, text, query="MEMORYERROR").entries) == 1
    assert _read(tmp_path, text, query="no such thing").entries == ()


def test_lines_split_across_a_chunk_boundary_are_joined(tmp_path):
    """The reader walks backwards in fixed byte blocks, and a block
    boundary knows nothing about lines. Read wrong, this shows up as
    truncated messages rather than as an error."""
    text = "".join(
        f"2026-09-09 10:00:{n:02d},000 INFO     omnichest3d.a: line number {n} with some padding\n"
        for n in range(60)
    )
    path = _log(tmp_path, text)

    entries = list(log_reader._entries_backwards(path))

    assert len(entries) == 60
    assert entries[0].message == "line number 59 with some padding"
    assert entries[-1].message == "line number 0 with some padding"
    # Same answer with a chunk far smaller than one line - the boundary
    # case the joining exists for, and one a default-sized block over a
    # test-sized file would never reach.
    for chunk in (1, 7, 64, 4096):
        assert [e.message for e in log_reader._entries_backwards(path, chunk)] == [
            e.message for e in entries
        ], f"chunk size {chunk}"


def test_rotated_backups_are_read_newest_first(tmp_path):
    """RotatingFileHandler numbers .1 as the most recent backup, so the
    numeric order is also the chronological one - and `.10` must not
    sort between `.1` and `.2`, which a plain glob would do."""
    _log(tmp_path, "2026-09-09 10:00:00,000 INFO     omnichest3d.a: newest\n")
    for n in (1, 2, 10):
        _log(tmp_path, f"2026-09-0{1} 10:00:00,000 INFO     omnichest3d.a: backup {n}\n", f"server.log.{n}")
    _log(tmp_path, "not a backup\n", "server.log.keep")

    paths = log_reader.rotated_paths(tmp_path / "server.log")

    assert [p.name for p in paths] == ["server.log", "server.log.1", "server.log.2", "server.log.10"]
    page = log_reader.read_entries(paths)
    assert [e.message for e in page.entries] == ["newest", "backup 1", "backup 2", "backup 10"]


def test_paging_skips_and_reports_whether_more_is_behind_it(tmp_path):
    text = "".join(
        f"2026-09-09 10:00:{n:02d},000 INFO     omnichest3d.a: line {n}\n" for n in range(10)
    )
    path = _log(tmp_path, text)

    first = log_reader.read_entries((path,), limit=4)
    assert [e.message for e in first.entries] == ["line 9", "line 8", "line 7", "line 6"]
    assert first.has_older

    second = log_reader.read_entries((path,), limit=4, skip=4)
    assert [e.message for e in second.entries] == ["line 5", "line 4", "line 3", "line 2"]
    assert second.has_older

    last = log_reader.read_entries((path,), limit=4, skip=8)
    assert [e.message for e in last.entries] == ["line 1", "line 0"]
    assert not last.has_older


def test_a_missing_log_file_is_not_an_error(tmp_path):
    assert log_reader.rotated_paths(tmp_path / "server.log") == ()
    page = log_reader.read_entries(())
    assert page.entries == ()
    assert page.files_read == ()


def test_a_search_that_matches_nothing_gives_up_rather_than_walking_50_mb(tmp_path, monkeypatch):
    monkeypatch.setattr(log_reader, "MAX_SCAN", 25)
    text = "".join(
        f"2026-09-09 10:00:00,000 INFO     omnichest3d.a: line {n}\n" for n in range(100)
    )

    page = _read(tmp_path, text, query="nothing matches this")

    assert page.entries == ()
    assert page.truncated
    assert page.scanned == 25
