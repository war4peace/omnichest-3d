"""One format for everything, and a file that stops growing."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler

import pytest

from omnichest3d.logging_setup import configure_logging, flush_log_handlers


@pytest.fixture(autouse=True)
def restore_root_logging():
    """Every test here reconfigures the root logger, which is process
    state the rest of the suite shares."""
    root = logging.getLogger()
    saved = list(root.handlers), root.level
    yield
    root.handlers, root.level = saved


def _handlers():
    return logging.getLogger().handlers


def test_without_a_file_it_logs_to_a_stream(tmp_path):
    configure_logging("INFO")

    assert len(_handlers()) == 1
    assert isinstance(_handlers()[0], logging.StreamHandler)
    assert not isinstance(_handlers()[0], RotatingFileHandler)


def test_a_log_file_replaces_the_stream_rather_than_joining_it(tmp_path):
    """With both, a server launched with a shell redirect writes every
    line twice - once into the rotating file and once into an unrotated
    one - and nothing is actually bounded."""
    configure_logging("INFO", tmp_path / "server.log")

    assert len(_handlers()) == 1
    assert isinstance(_handlers()[0], RotatingFileHandler)


def test_the_file_gets_the_same_format_as_everything_else(tmp_path):
    log = tmp_path / "server.log"
    configure_logging("INFO", log)

    logging.getLogger("omnichest3d.test").info("hello")
    flush_log_handlers()

    line = log.read_text().strip()
    assert line.endswith("INFO     omnichest3d.test: hello")
    # A real timestamp, not just a level.
    assert line[:4].isdigit() and line[4] == "-"


def test_uvicorns_own_lines_do_not_say_error(tmp_path, capsys):
    """`uvicorn.error` is its logger for all but the access lines, and says
    "Application startup complete." at INFO: both the file and the console,
    which is Docker's log, name it `uvicorn`. The level still says error,
    with its traceback, and no other handler's record is changed."""
    log = tmp_path / "server.log"
    configure_logging("INFO", log, also_stderr=True)
    seen = []

    class Another(logging.Handler):
        def emit(self, record):
            seen.append(record.name)

    logging.getLogger().addHandler(Another())
    server = logging.getLogger("uvicorn.error")
    server.info("Application startup complete.")
    try:
        raise ValueError("no such luck")
    except ValueError:
        server.exception("Exception in ASGI application")
    flush_log_handlers()

    for written in (log.read_text(), capsys.readouterr().err):
        assert "INFO     uvicorn: Application startup complete." in written
        assert "ERROR    uvicorn: Exception in ASGI application\nTraceback" in written
        assert "ValueError: no such luck" in written
        assert "uvicorn.error" not in written
    assert seen == ["uvicorn.error", "uvicorn.error"]


def test_a_uvicorn_access_line_comes_out_timestamped(tmp_path):
    """The item's headline: uvicorn's own dictConfig prints a level and
    the request and no time at all, so `serve` passes log_config=None and
    those loggers propagate to this handler instead."""
    log = tmp_path / "server.log"
    configure_logging("INFO", log)

    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d', "192.0.2.90:33501", "GET", "/admin/import", "1.1", 200
    )
    flush_log_handlers()

    line = log.read_text().strip()
    assert 'uvicorn.access: 192.0.2.90:33501 - "GET /admin/import HTTP/1.1" 200' in line
    assert line[:4].isdigit()


def test_the_file_really_rotates(tmp_path):
    log = tmp_path / "server.log"
    configure_logging("INFO", log, max_bytes=2_000, backups=2)

    for i in range(200):
        logging.getLogger("omnichest3d.test").info("line %d, padded out a bit to make bytes", i)
    flush_log_handlers()

    assert log.is_file()
    assert (tmp_path / "server.log.1").is_file()
    assert (tmp_path / "server.log.2").is_file()
    # backupCount=2 means exactly that: the third generation is dropped.
    assert not (tmp_path / "server.log.3").exists()
    assert all(p.stat().st_size < 4_000 for p in tmp_path.glob("server.log*"))


def test_the_directory_is_created_if_it_is_missing(tmp_path):
    configure_logging("INFO", tmp_path / "logs" / "deeper" / "server.log")

    logging.getLogger("omnichest3d.test").info("hello")
    flush_log_handlers()

    assert (tmp_path / "logs" / "deeper" / "server.log").is_file()


def test_a_log_file_that_cannot_be_opened_falls_back_to_stderr(tmp_path):
    """A server that will not start because it could not open its log is
    a worse outcome than a server logging to stderr."""
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("in the way")

    configure_logging("INFO", blocked / "server.log")

    assert len(_handlers()) == 1
    assert isinstance(_handlers()[0], logging.StreamHandler)


def test_configuring_twice_replaces_the_handler(tmp_path):
    """basicConfig is otherwise a silent no-op the second time, which
    would leave a log file configured later pointing at a handler that
    was never installed."""
    configure_logging("INFO")
    configure_logging("INFO", tmp_path / "server.log")

    assert len(_handlers()) == 1
    assert isinstance(_handlers()[0], RotatingFileHandler)


def test_the_level_is_honoured(tmp_path):
    log = tmp_path / "server.log"
    configure_logging("WARNING", log)

    logging.getLogger("omnichest3d.test").info("quiet")
    logging.getLogger("omnichest3d.test").warning("loud")
    flush_log_handlers()

    body = log.read_text()
    assert "loud" in body and "quiet" not in body


def test_flushing_does_not_close_the_handlers(tmp_path):
    """It runs immediately before an execv that can fail, leaving this
    process alive and still needing to log."""
    log = tmp_path / "server.log"
    configure_logging("INFO", log)

    flush_log_handlers()
    logging.getLogger("omnichest3d.test").info("still working")
    flush_log_handlers()

    assert "still working" in log.read_text()


def test_with_also_stderr_the_file_and_the_console_get_every_line(tmp_path, capsys):
    """What a container's image asks for (OMNICHEST_LOG_TO_STDERR): the Logs
    page reads the file, and Docker's log the console."""
    configure_logging("INFO", tmp_path / "server.log", also_stderr=True)
    logging.getLogger("omnichest3d.test").info("one line, twice")
    for handler in _handlers():
        handler.flush()

    assert [type(h) for h in _handlers()] == [RotatingFileHandler, logging.StreamHandler]
    assert "one line, twice" in (tmp_path / "server.log").read_text()
    assert "INFO     omnichest3d.test: one line, twice" in capsys.readouterr().err


def test_also_stderr_without_a_file_is_one_stream(tmp_path):
    configure_logging("INFO", also_stderr=True)

    assert len(_handlers()) == 1
