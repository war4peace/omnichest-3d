"""Export's pages with no Moonraker key in them (key_free_pages.py), on
databases built to reach each part of SQLite's file format that a key can
be in."""

import sqlite3

import pytest

from omnichest3d import key_free_pages, library_db

KEYS = {"short": "ab", "real": "0123456789abcdef" * 2, "long": "k" * 9 + "Z" * 12_000}


def _sent(conn, path):
    """The file as Export would send it, and what it read it from."""
    in_place = key_free_pages.pages_without_keys(conn)
    pages = conn.execute("SELECT pgno, data FROM sqlite_dbpage ORDER BY pgno").fetchall()
    path.write_bytes(b"".join(in_place.get(number, page) for number, page in pages))
    sent = sqlite3.connect(path)
    sent.row_factory = sqlite3.Row
    return sent


def _database(tmp_path, page_size=4096):
    conn = sqlite3.connect(tmp_path / "live.db")
    conn.execute(f"PRAGMA page_size = {page_size}")
    conn.execute("PRAGMA secure_delete = OFF")
    conn.execute(
        "CREATE TABLE printers (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, volume_x_mm REAL, "
        "moonraker_url TEXT, moonraker_key TEXT, last_seen_at TEXT, monitoring_enabled INTEGER NOT NULL DEFAULT 1)"
    )
    return conn


@pytest.mark.parametrize("page_size", [512, 4096, 65536])
def test_every_key_goes_and_nothing_else_does(tmp_path, page_size):
    """Sixty printers, so that the table is a tree of pages, and keys from
    two characters to more than a page holds. The short one is in a name
    and an address too, where it stays."""
    conn = _database(tmp_path, page_size)
    kinds = [None, *KEYS.values()]
    rows = [
        (n, f"cab {n}", n * 1.5, f"http://ab{n}.home", kinds[n % 4], "2026-12-13T10:00:00+00:00", n % 2)
        for n in range(1, 61)
    ]
    conn.executemany("INSERT INTO printers VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    conn.commit()

    sent = _sent(conn, tmp_path / "sent.db")

    assert sent.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    got = sent.execute("SELECT * FROM printers ORDER BY id").fetchall()
    for before, after in zip(rows, got, strict=True):
        assert tuple(after)[:4] + tuple(after)[5:] == before[:4] + before[5:]
        assert library_db.moonraker_key_left_out(after) is (before[4] is not None)
    held = (tmp_path / "sent.db").read_bytes()
    assert KEYS["real"].encode() not in held and b"Z" * 100 not in held
    # It can be written to as any database can.
    sent.execute("UPDATE printers SET moonraker_key = 'typed again' WHERE id = 2")
    sent.execute("DELETE FROM printers WHERE id > 30")
    sent.commit()
    assert sent.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_what_is_left_of_a_key_gone_before_is_not_sent(tmp_path):
    """SQLite leaves in the file what it deletes: a key cleared, a row
    written anew, and a table dropped."""
    conn = _database(tmp_path)
    key = KEYS["real"]
    conn.execute("INSERT INTO printers (name, moonraker_key) VALUES ('Voron', ?)", (key,))
    conn.execute("CREATE TABLE older AS SELECT value, ? AS moonraker_key FROM json_each('[1, 2, 3]')", (key,))
    conn.executemany("INSERT INTO older VALUES (?, ?)", [(n, key) for n in range(2000)])
    conn.commit()
    conn.execute("UPDATE printers SET moonraker_key = NULL, last_seen_at = '2026-12-13T10:00:00+00:00'")
    conn.execute("DROP TABLE older")
    conn.commit()
    assert key.encode() in (tmp_path / "live.db").read_bytes()
    assert conn.execute("PRAGMA freelist_count").fetchone()[0] > 10

    sent = _sent(conn, tmp_path / "sent.db")

    assert key.encode() not in (tmp_path / "sent.db").read_bytes()
    assert sent.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert sent.execute("SELECT moonraker_key FROM printers").fetchone()[0] is None
    # The free pages are used again as any others.
    sent.execute("CREATE TABLE later AS SELECT value FROM json_each('[1, 2, 3]')")
    sent.executemany("INSERT INTO later VALUES (?)", [("x" * 500,) for _ in range(400)])
    sent.commit()
    assert sent.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_a_row_from_before_the_column_and_a_database_without_printers(tmp_path):
    conn = sqlite3.connect(tmp_path / "live.db")
    conn.execute("CREATE TABLE other (id INTEGER PRIMARY KEY)")
    conn.commit()
    assert key_free_pages.pages_without_keys(conn) == {}
    conn.execute("CREATE TABLE printers (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO printers (name) VALUES ('Mono')")
    conn.execute("ALTER TABLE printers ADD COLUMN moonraker_key TEXT")
    conn.commit()

    sent = _sent(conn, tmp_path / "sent.db")

    assert tuple(sent.execute("SELECT * FROM printers").fetchone()) == (1, "Mono", None)
