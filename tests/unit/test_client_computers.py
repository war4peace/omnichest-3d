"""Client computers and their pairings, at the database layer, plus the
pure helpers in webui/pairing.py and the key check in webui/deps.py
(architecture.md, "Client computers and API keys")."""

import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from omnichest3d import library_db
from omnichest3d.webui import deps, pairing

PAST = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()


def _conn(tmp_path):
    conn = library_db.connect(tmp_path)
    library_db.initialize_schema(conn)
    return conn


def _user(conn, name="owner", role="admin"):
    return library_db.add_user(conn, name, role=role)


def _start(conn, code="BCDFGHJK", device="device-1", name="DESKTOP-PC", *, max_pending=20):
    return library_db.add_computer_pairing(
        conn,
        device_code_hash=pairing.hash_secret(device),
        user_code=code,
        computer_name=name,
        requested_ip="192.0.2.7",
        expires_at=pairing.pairing_expiry_iso(),
        max_pending=max_pending,
    )


def _pair(conn, user_id, *, code="BCDFGHJK", device="device-1", name="DESKTOP-PC", key="omnichest_key-1", replace=None):
    """A whole pairing, start to claim. Returns the key-lookup row."""
    _start(conn, code, device, name)
    assert library_db.approve_computer_pairing(conn, code, user_id, replace)
    return library_db.claim_computer_pairing(conn, pairing.hash_secret(device), pairing.hash_secret(key))


def _expire_all_pairings(conn):
    with conn:
        conn.execute("UPDATE computer_pairings SET expires_at = ?", (PAST,))


# --- the schema itself -------------------------------------------------


def test_a_fresh_database_has_both_tables(tmp_path):
    conn = _conn(tmp_path)
    names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"client_computers", "computer_pairings"} <= names
    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 26


def test_the_new_tables_arrive_on_an_existing_database(tmp_path):
    """Schema 26 is a pure addition, like 21: a database one version
    behind only has to replay the script."""
    conn = _conn(tmp_path)
    user_id = _user(conn)
    conn.execute("PRAGMA user_version = 25")
    conn.executescript("DROP TABLE computer_pairings; DROP TABLE client_computers;")

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION
    row = _pair(conn, user_id)
    assert row["computer_name"] == "DESKTOP-PC"
    assert library_db.count_users(conn) == 1


def _computers_sql(conn) -> str:
    return conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='client_computers'").fetchone()[0]


def test_a_revoked_computers_id_is_never_given_again(tmp_path):
    """The highest-numbered computer revoked, the next one paired takes a
    new id. SQLite gave it the revoked one's, and with it this browser's
    choice of that computer on the Computers page."""
    conn = _conn(tmp_path)
    user_id = _user(conn)
    _pair(conn, user_id, code="BBBBBBBB", device="d1", name="DESKTOP-PC", key="omnichest_k1")
    old = _pair(conn, user_id, code="CCCCCCCC", device="d2", name="OLD-DESKTOP", key="omnichest_k2")
    assert library_db.delete_client_computer(conn, old["computer_id"])

    new = _pair(conn, user_id, code="DDDDDDDD", device="d3", name="NEW-LAPTOP", key="omnichest_k3")

    assert new["computer_id"] > old["computer_id"]
    assert "AUTOINCREMENT" in _computers_sql(conn)


def _before_schema_85(conn) -> None:
    """The computers table as it was before schema 85: ids without
    AUTOINCREMENT, which SQLite gives again once the highest is gone."""
    sql = _computers_sql(conn)
    conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute(sql.replace("client_computers", "client_computers_old").replace(" AUTOINCREMENT", ""))
    conn.execute("INSERT INTO client_computers_old SELECT * FROM client_computers")
    conn.execute("DROP TABLE client_computers")
    conn.execute("ALTER TABLE client_computers_old RENAME TO client_computers")
    conn.execute("DELETE FROM sqlite_sequence WHERE name = 'client_computers'")
    conn.execute("PRAGMA user_version = 84")
    conn.commit()
    conn.execute("PRAGMA foreign_keys = ON")


def test_schema_85_keeps_every_computer_and_its_pairing_and_gives_no_id_twice(tmp_path):
    """The table is rebuilt with AUTOINCREMENT. Its rows keep their ids
    and their keys, and a pairing waiting to overwrite a computer, which
    cascades from it, is not taken by the rebuild's DROP."""
    conn = _conn(tmp_path)
    user_id = _user(conn)
    first = _pair(conn, user_id, code="BBBBBBBB", device="d1", name="DESKTOP-PC", key="omnichest_k1")
    last = _pair(conn, user_id, code="CCCCCCCC", device="d2", name="LAPTOP", key="omnichest_k2")
    library_db.set_client_computer_helper(
        conn, first["computer_id"], version="0.1.6+abcdef0", platform="linux", built_at="2026-12-07T20:00:00Z"
    )
    _start(conn, code="DDDDDDDD", device="d3", name="LAPTOP")
    assert library_db.approve_computer_pairing(conn, "DDDDDDDD", user_id, last["computer_id"])
    before = [tuple(row) for row in conn.execute("SELECT * FROM client_computers ORDER BY id")]
    _before_schema_85(conn)
    assert "AUTOINCREMENT" not in _computers_sql(conn)

    library_db.initialize_schema(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == library_db._SCHEMA_VERSION >= 85
    assert "AUTOINCREMENT" in _computers_sql(conn)
    assert [tuple(row) for row in conn.execute("SELECT * FROM client_computers ORDER BY id")] == before
    assert [tuple(row) for row in conn.execute("SELECT user_code, replace_computer_id FROM computer_pairings")] == [
        ("DDDDDDDD", last["computer_id"])
    ]
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    kept = library_db.get_client_computer_by_key_hash(conn, pairing.hash_secret("omnichest_k1"))
    assert kept["computer_name"] == "DESKTOP-PC"
    assert library_db.delete_client_computer(conn, last["computer_id"])
    assert conn.execute("SELECT COUNT(*) FROM computer_pairings").fetchone()[0] == 0
    new = _pair(conn, user_id, code="FFFFFFFF", device="d4", name="NEW-LAPTOP", key="omnichest_k4")
    assert new["computer_id"] == last["computer_id"] + 1
    library_db.initialize_schema(conn)  # replayed: nothing to do
    assert library_db.get_client_computer(conn, new["computer_id"])["name"] == "NEW-LAPTOP"


# --- starting a pairing ------------------------------------------------


def test_starting_a_pairing_stores_it_with_hashes_only(tmp_path):
    conn = _conn(tmp_path)
    assert _start(conn, device="the-secret") is not None
    row = library_db.get_computer_pairing_by_user_code(conn, "BCDFGHJK")
    assert row["device_code_hash"] == pairing.hash_secret("the-secret")
    assert row["computer_name"] == "DESKTOP-PC"
    assert row["requested_ip"] == "192.0.2.7"
    assert row["approved_user_id"] is None
    stored = " ".join(str(v) for v in row)
    assert "the-secret" not in stored


def test_the_cap_counts_live_pairings_only(tmp_path):
    conn = _conn(tmp_path)
    assert _start(conn, "BBBBBBBB", "d1", max_pending=2) is not None
    assert _start(conn, "CCCCCCCC", "d2", max_pending=2) is not None
    assert _start(conn, "DDDDDDDD", "d3", max_pending=2) is None
    _expire_all_pairings(conn)
    assert _start(conn, "FFFFFFFF", "d4", max_pending=2) is not None
    # The expired ones were purged by that call, not merely skipped.
    assert conn.execute("SELECT COUNT(*) FROM computer_pairings").fetchone()[0] == 1


def test_a_user_code_clash_raises_so_the_caller_can_draw_again(tmp_path):
    conn = _conn(tmp_path)
    _start(conn, "BBBBBBBB", "d1")
    with pytest.raises(sqlite3.IntegrityError):
        _start(conn, "BBBBBBBB", "d2")


def test_lookups_ignore_expired_pairings(tmp_path):
    conn = _conn(tmp_path)
    _start(conn, device="d1")
    _expire_all_pairings(conn)
    assert library_db.get_computer_pairing_by_user_code(conn, "BCDFGHJK") is None
    assert library_db.get_computer_pairing_by_device_code(conn, pairing.hash_secret("d1")) is None


def test_expired_pairings_can_be_purged(tmp_path):
    conn = _conn(tmp_path)
    _start(conn, "BBBBBBBB", "d1")
    _start(conn, "CCCCCCCC", "d2")
    with conn:
        conn.execute("UPDATE computer_pairings SET expires_at = ? WHERE user_code = 'BBBBBBBB'", (PAST,))
    assert library_db.delete_expired_computer_pairings(conn) == 1
    assert library_db.get_computer_pairing_by_user_code(conn, "CCCCCCCC") is not None


# --- approving ---------------------------------------------------------


def test_the_first_approval_wins(tmp_path):
    conn = _conn(tmp_path)
    first, second = _user(conn, "first"), _user(conn, "second")
    _start(conn)
    assert library_db.approve_computer_pairing(conn, "BCDFGHJK", first)["computer_name"] == "DESKTOP-PC"
    assert library_db.approve_computer_pairing(conn, "BCDFGHJK", second) is None
    assert library_db.get_computer_pairing_by_user_code(conn, "BCDFGHJK")["approved_user_id"] == first


def test_an_expired_or_unknown_code_cannot_be_approved(tmp_path):
    conn = _conn(tmp_path)
    user_id = _user(conn)
    assert library_db.approve_computer_pairing(conn, "BCDFGHJK", user_id) is None
    _start(conn)
    _expire_all_pairings(conn)
    assert library_db.approve_computer_pairing(conn, "BCDFGHJK", user_id) is None


def test_approving_an_overwrite_of_a_missing_entry_fails(tmp_path):
    conn = _conn(tmp_path)
    user_id = _user(conn)
    _start(conn)
    with pytest.raises(sqlite3.IntegrityError):
        library_db.approve_computer_pairing(conn, "BCDFGHJK", user_id, replace_computer_id=999)


# --- claiming ----------------------------------------------------------


def test_a_pending_pairing_cannot_be_claimed_and_stays(tmp_path):
    conn = _conn(tmp_path)
    _start(conn, device="d1")
    assert library_db.claim_computer_pairing(conn, pairing.hash_secret("d1"), pairing.hash_secret("k")) is None
    assert library_db.get_computer_pairing_by_device_code(conn, pairing.hash_secret("d1")) is not None


def test_claiming_creates_the_computer_and_spends_the_pairing(tmp_path):
    conn = _conn(tmp_path)
    user_id = _user(conn, "owner", role="viewer")
    row = _pair(conn, user_id, device="d1", key="omnichest_k1")
    assert row["computer_name"] == "DESKTOP-PC"
    assert row["user_id"] == user_id
    assert row["display_name"] == "owner"
    assert row["role"] == "viewer"
    assert conn.execute("SELECT COUNT(*) FROM computer_pairings").fetchone()[0] == 0
    # A replay finds nothing, so a device code yields one key at most.
    second_key = pairing.hash_secret("omnichest_k2")
    assert library_db.claim_computer_pairing(conn, pairing.hash_secret("d1"), second_key) is None
    assert library_db.get_client_computer_by_key_hash(conn, second_key) is None


def test_an_approved_but_expired_pairing_cannot_be_claimed(tmp_path):
    conn = _conn(tmp_path)
    user_id = _user(conn)
    _start(conn, device="d1")
    library_db.approve_computer_pairing(conn, "BCDFGHJK", user_id)
    _expire_all_pairings(conn)
    assert library_db.claim_computer_pairing(conn, pairing.hash_secret("d1"), pairing.hash_secret("k")) is None
    assert library_db.list_client_computers(conn) == []


def test_the_plain_key_is_stored_nowhere(tmp_path):
    conn = _conn(tmp_path)
    user_id = _user(conn)
    _pair(conn, user_id, device="the-device-code", key="omnichest_the-api-key")
    for table in ("client_computers", "computer_pairings"):
        for row in conn.execute(f"SELECT * FROM {table}"):
            text = " ".join(str(v) for v in row)
            assert "the-api-key" not in text
            assert "the-device-code" not in text


def test_an_overwrite_rekeys_the_entry_and_keeps_its_owner(tmp_path):
    conn = _conn(tmp_path)
    viewer = _user(conn, "viewer", role="viewer")
    admin = _user(conn, "admin")
    old = _pair(conn, viewer, code="BBBBBBBB", device="d1", key="omnichest_old")
    with conn:
        conn.execute(
            "UPDATE client_computers"
            " SET last_seen_at = '2026-01-01', last_seen_ip = '192.0.2.1', paired_at = '2026-01-01'"
        )

    # The admin approves the new pairing as an overwrite of the viewer's entry.
    new = _pair(conn, admin, code="CCCCCCCC", device="d2", key="omnichest_new", replace=old["computer_id"])

    assert new["computer_id"] == old["computer_id"]
    assert new["user_id"] == viewer
    assert new["display_name"] == "viewer"
    assert library_db.get_client_computer_by_key_hash(conn, pairing.hash_secret("omnichest_old")) is None
    entry = library_db.get_client_computer(conn, old["computer_id"])
    assert entry["last_seen_at"] is None
    assert entry["last_seen_ip"] is None
    assert entry["paired_at"] > "2026-01-01"
    assert len(library_db.list_client_computers(conn)) == 1


def test_revoking_the_overwrite_target_takes_the_pairing_with_it(tmp_path):
    conn = _conn(tmp_path)
    user_id = _user(conn)
    old = _pair(conn, user_id, code="BBBBBBBB", device="d1", key="omnichest_old")
    _start(conn, "CCCCCCCC", "d2")
    library_db.approve_computer_pairing(conn, "CCCCCCCC", user_id, old["computer_id"])

    assert library_db.delete_client_computer(conn, old["computer_id"])

    assert library_db.get_computer_pairing_by_device_code(conn, pairing.hash_secret("d2")) is None
    new_key = pairing.hash_secret("omnichest_new")
    assert library_db.claim_computer_pairing(conn, pairing.hash_secret("d2"), new_key) is None
    assert library_db.list_client_computers(conn) == []


# --- names -------------------------------------------------------------


def test_a_repeated_name_gets_a_suffix_ignoring_case(tmp_path):
    conn = _conn(tmp_path)
    user_id = _user(conn)
    _pair(conn, user_id, code="BBBBBBBB", device="d1", key="omnichest_1", name="PC")
    _pair(conn, user_id, code="CCCCCCCC", device="d2", key="omnichest_2", name="pc")
    _pair(conn, user_id, code="DDDDDDDD", device="d3", key="omnichest_3", name="PC")
    assert [r["name"] for r in library_db.list_client_computers(conn, user_id)] == ["PC", "pc (2)", "PC (3)"]


def test_a_suffixed_name_still_fits(tmp_path):
    conn = _conn(tmp_path)
    user_id = _user(conn)
    long_name = "x" * library_db.CLIENT_COMPUTER_NAME_MAX
    _pair(conn, user_id, code="BBBBBBBB", device="d1", key="omnichest_1", name=long_name)
    second = _pair(conn, user_id, code="CCCCCCCC", device="d2", key="omnichest_2", name=long_name)
    assert second["computer_name"].endswith(" (2)")
    assert len(second["computer_name"]) == library_db.CLIENT_COMPUTER_NAME_MAX


def test_two_accounts_may_use_the_same_name(tmp_path):
    conn = _conn(tmp_path)
    first, second = _user(conn, "first"), _user(conn, "second")
    _pair(conn, first, code="BBBBBBBB", device="d1", key="omnichest_1")
    row = _pair(conn, second, code="CCCCCCCC", device="d2", key="omnichest_2")
    assert row["computer_name"] == "DESKTOP-PC"


def test_renaming_to_a_taken_name_raises(tmp_path):
    conn = _conn(tmp_path)
    user_id = _user(conn)
    _pair(conn, user_id, code="BBBBBBBB", device="d1", key="omnichest_1", name="Desk")
    laptop = _pair(conn, user_id, code="CCCCCCCC", device="d2", key="omnichest_2", name="Laptop")
    with pytest.raises(sqlite3.IntegrityError):
        library_db.set_client_computer_name(conn, laptop["computer_id"], "DESK")
    library_db.set_client_computer_name(conn, laptop["computer_id"], "Laptop 2")
    assert library_db.get_client_computer(conn, laptop["computer_id"])["name"] == "Laptop 2"


def test_same_named_entries_are_found_per_account_or_everywhere(tmp_path):
    conn = _conn(tmp_path)
    first, second = _user(conn, "first"), _user(conn, "second")
    _pair(conn, first, code="BBBBBBBB", device="d1", key="omnichest_1")
    _pair(conn, second, code="CCCCCCCC", device="d2", key="omnichest_2")
    assert [r["owner_name"] for r in library_db.find_same_named_computers(conn, "desktop-pc", first)] == ["first"]
    assert [r["owner_name"] for r in library_db.find_same_named_computers(conn, "DESKTOP-PC", None)] == [
        "first",
        "second",
    ]
    assert library_db.find_same_named_computers(conn, "LAPTOP", None) == []


# --- the key, its account, and visits ----------------------------------


def test_a_role_change_applies_to_the_key_at_once(tmp_path):
    conn = _conn(tmp_path)
    user_id = _user(conn, "someone", role="viewer")
    _pair(conn, user_id, key="omnichest_k")
    library_db.set_user_role(conn, user_id, "admin")
    assert library_db.get_client_computer_by_key_hash(conn, pairing.hash_secret("omnichest_k"))["role"] == "admin"


def test_a_visit_is_written_only_when_it_is_news(tmp_path):
    conn = _conn(tmp_path)
    user_id = _user(conn)
    computer_id = _pair(conn, user_id)["computer_id"]
    threshold = pairing.seen_threshold_iso()

    assert library_db.mark_client_computer_seen(conn, computer_id, "192.0.2.7", unless_seen_since=threshold)
    assert not library_db.mark_client_computer_seen(conn, computer_id, "192.0.2.7", unless_seen_since=threshold)
    # A new address is news even inside the throttle.
    assert library_db.mark_client_computer_seen(conn, computer_id, "192.0.2.8", unless_seen_since=threshold)
    # So is an old visit.
    with conn:
        conn.execute("UPDATE client_computers SET last_seen_at = ?", (PAST,))
    assert library_db.mark_client_computer_seen(conn, computer_id, "192.0.2.8", unless_seen_since=threshold)
    assert library_db.get_client_computer(conn, computer_id)["last_seen_ip"] == "192.0.2.8"


class _Request:
    """The two things deps.authenticate_computer reads from a request."""

    def __init__(self, key, host="192.0.2.7"):
        self.headers = {"authorization": f"Bearer {key}"}
        self.client = SimpleNamespace(host=host)


def _stale_visit(conn):
    with conn:
        conn.execute("UPDATE client_computers SET last_seen_at = ?", (PAST,))


def test_a_heartbeat_that_cannot_take_the_write_lock_does_not_fail_the_request(tmp_path, caplog):
    """The visit is a courtesy. Behind a held write lock it is skipped, not
    the request, and the next request records it."""
    conn = _conn(tmp_path)
    computer_id = _pair(conn, _user(conn))["computer_id"]
    _stale_visit(conn)
    conn.execute("PRAGMA busy_timeout = 100")
    holder = library_db.connect(tmp_path)
    holder.execute("BEGIN IMMEDIATE")  # a pipeline job's write, or a stalled one
    try:
        with caplog.at_level(logging.INFO, logger="omnichest3d.webui.deps"):
            computer = deps.authenticate_computer(conn, _Request("omnichest_key-1"))
    finally:
        holder.rollback()
        holder.close()

    assert computer["computer_id"] == computer_id
    assert library_db.get_client_computer(conn, computer_id)["last_seen_at"] == PAST
    assert "did not record the visit of computer 'DESKTOP-PC'" in caplog.text
    deps.authenticate_computer(conn, _Request("omnichest_key-1"))
    assert library_db.get_client_computer(conn, computer_id)["last_seen_at"] > PAST


def test_any_other_database_error_in_the_heartbeat_is_still_raised(tmp_path, monkeypatch):
    conn = _conn(tmp_path)
    _pair(conn, _user(conn))
    _stale_visit(conn)
    error = sqlite3.OperationalError("disk I/O error")
    error.sqlite_errorcode = sqlite3.SQLITE_IOERR

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(library_db, "mark_client_computer_seen", fail)
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        deps.authenticate_computer(conn, _Request("omnichest_key-1"))


def test_revoking_reports_whether_there_was_anything(tmp_path):
    conn = _conn(tmp_path)
    user_id = _user(conn)
    computer_id = _pair(conn, user_id, key="omnichest_k")["computer_id"]
    assert library_db.delete_client_computer(conn, computer_id)
    assert not library_db.delete_client_computer(conn, computer_id)
    assert library_db.get_client_computer_by_key_hash(conn, pairing.hash_secret("omnichest_k")) is None


def test_deleting_a_user_takes_their_computers_and_approvals(tmp_path):
    conn = _conn(tmp_path)
    gone, stays = _user(conn, "gone"), _user(conn, "stays")
    _pair(conn, gone, code="BBBBBBBB", device="d1", key="omnichest_1")
    _pair(conn, stays, code="CCCCCCCC", device="d2", key="omnichest_2")
    _start(conn, "DDDDDDDD", "d3")
    library_db.approve_computer_pairing(conn, "DDDDDDDD", gone)

    with conn:
        conn.execute("DELETE FROM users WHERE id = ?", (gone,))

    assert [r["owner_name"] for r in library_db.list_client_computers(conn)] == ["stays"]
    assert library_db.get_computer_pairing_by_device_code(conn, pairing.hash_secret("d3")) is None


def test_listing_one_account_or_all_and_the_waiting_list(tmp_path):
    conn = _conn(tmp_path)
    first, second = _user(conn, "first"), _user(conn, "second")
    _pair(conn, first, code="BBBBBBBB", device="d1", key="omnichest_1", name="Zeta")
    _pair(conn, second, code="CCCCCCCC", device="d2", key="omnichest_2", name="Alpha")
    assert [r["name"] for r in library_db.list_client_computers(conn, first)] == ["Zeta"]
    assert [(r["owner_name"], r["name"]) for r in library_db.list_client_computers(conn)] == [
        ("first", "Zeta"),
        ("second", "Alpha"),
    ]

    _start(conn, "DDDDDDDD", "d3", name="Waiting PC")
    library_db.approve_computer_pairing(conn, "DDDDDDDD", first)
    waiting = library_db.list_pending_computer_pairings(conn, first)
    assert [w["computer_name"] for w in waiting] == ["Waiting PC"]
    assert library_db.list_pending_computer_pairings(conn, second) == []


# --- webui/pairing.py --------------------------------------------------


@pytest.mark.parametrize("typed", ["BCDF-GHJK", "bcdf ghjk", " bcdfghjk ", "BcDf-gHjK"])
def test_typed_codes_are_forgiven_case_spaces_and_the_dash(typed):
    assert pairing.normalize_user_code(typed) == "BCDFGHJK"


@pytest.mark.parametrize("typed", ["", "BCDF-GHJ", "BCDF-GHJKL", "AEIO-U123", "BCDF_GHJK", "B" * 100])
def test_anything_else_is_not_a_code(typed):
    assert pairing.normalize_user_code(typed) is None


def test_new_codes_use_the_alphabet_and_format_with_a_dash():
    for _ in range(50):
        code = pairing.new_user_code()
        assert len(code) == pairing.USER_CODE_LENGTH
        assert set(code) <= set(pairing.USER_CODE_ALPHABET)
        assert pairing.normalize_user_code(pairing.format_user_code(code)) == code
    assert pairing.format_user_code("BCDFGHJK") == "BCDF-GHJK"


def test_keys_carry_the_prefix_and_secrets_hash_consistently():
    key = pairing.new_api_key()
    assert key.startswith("omnichest_")
    assert len(key) > 40
    assert pairing.new_api_key() != key
    digest = pairing.hash_secret(key)
    assert digest == pairing.hash_secret(key)
    assert len(digest) == 64
    assert int(digest, 16) >= 0


@pytest.mark.parametrize(
    ("raw", "cleaned"),
    [
        ("DESKTOP-PC", "DESKTOP-PC"),
        ("  Living\troom\n PC  ", "Living room PC"),
        ("evil\u202eexe.gpj", "evilexe.gpj"),
        ("zero\u200bwidth", "zerowidth"),
        ("nul\x00byte", "nulbyte"),
        ("Cafe\u0301", "Caf\u00e9"),
        ("\u200b\u202e", ""),
        ("", ""),
    ],
)
def test_names_are_cleaned(raw, cleaned):
    assert pairing.clean_computer_name(raw) == cleaned


def test_names_are_cut_to_the_limit():
    assert len(pairing.clean_computer_name("y" * 500)) == library_db.CLIENT_COMPUTER_NAME_MAX
    assert pairing.clean_computer_name("a" * 63 + " b") == "a" * 63
