"""The in-memory, per-session store (omnichest3d/webui/session_prefs.py),
which holds where this browser's "Open in ..." clicks go. The pack list's
sort is on the session's row, so that a restart does not reset it.

Small enough to test on its own, and worth testing on its own for the
same reason pipeline_jobs.py is: it holds process-lifetime state that no
request can inspect, so a route-level test can only observe it through
whatever the page happens to render. A logout is `forget`. Everything
else here is about not letting a store nothing prunes grow without a
bound.
"""

from omnichest3d.webui.session_prefs import OPEN_TARGET as KEY, SessionPreferences


def test_a_session_nobody_has_seen_gets_the_default():
    assert SessionPreferences().get("token-a", KEY, "auto") == "auto"


def test_what_a_session_set_is_what_it_reads_back():
    prefs = SessionPreferences()
    prefs.set("token-a", KEY, "7")
    assert prefs.get("token-a", KEY, "auto") == "7"


def test_a_key_the_session_never_set_still_falls_back():
    prefs = SessionPreferences()
    prefs.set("token-a", KEY, "3")
    assert prefs.get("token-a", "columns", "x") == "x"


def test_sessions_do_not_see_each_other():
    """Keyed by session token, not by user. Two machines logged in as the
    same person are two sessions, and one choosing where its models open
    has no business choosing for the other."""
    prefs = SessionPreferences()
    prefs.set("token-a", KEY, "3")
    assert prefs.get("token-b", KEY, "auto") == "auto"


def test_forgetting_a_session_returns_it_to_the_default():
    prefs = SessionPreferences()
    prefs.set("token-a", KEY, "3")
    prefs.forget("token-a")
    assert prefs.get("token-a", KEY, "auto") == "auto"


def test_forgetting_a_session_nobody_has_seen_is_not_an_error():
    """Reached from the logout route, which runs for every session -
    including one that never opened the pack list."""
    SessionPreferences().forget("token-a")


def test_the_store_is_bounded_and_drops_the_least_recently_used():
    """Nothing removes an entry except a logout, and every login makes a
    new token, so a server left running for months would otherwise hold
    one small dict per login forever. Evicting costs the evicted session
    its sort order, which is a click."""
    prefs = SessionPreferences(max_sessions=2)
    prefs.set("token-a", KEY, "3")
    prefs.set("token-b", KEY, "5")
    prefs.get("token-a", KEY, "auto")          # a is now the more recently used

    prefs.set("token-c", KEY, "9")

    assert prefs.get("token-b", KEY, "auto") == "auto"       # b is the one that went
    assert prefs.get("token-a", KEY, "auto") == "3"
    assert prefs.get("token-c", KEY, "auto") == "9"


def test_choosing_again_counts_as_using_the_session():
    """`set` refreshes the entry's place in the queue as well as `get`.
    A session that keeps changing its sort and never re-reads it - the
    shape of a reader clicking through the sort chips - is an active
    session, not a stale one."""
    prefs = SessionPreferences(max_sessions=2)
    prefs.set("token-a", KEY, "3")
    prefs.set("token-b", KEY, "5")
    prefs.set("token-a", KEY, "9")

    prefs.set("token-c", KEY, "3")

    assert prefs.get("token-b", KEY, "auto") == "auto"       # b is the stale one now
    assert prefs.get("token-a", KEY, "auto") == "9"
