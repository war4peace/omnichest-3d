"""Password hashing, session tokens, and CSRF checking (architecture.md,
"Passwords and sessions" - decided: auth extends the existing minimal users table, server-
side sessions, CSRF via a per-session double-submit cookie).

Sessions are NOT the CSRF mechanism - SESSION_COOKIE_NAME identifies a
logged-in user (looked up in the sessions table); CSRF_COOKIE_NAME is a
separate, stateless, double-submit cookie that exists independently of
login state, which is what lets /setup and /login (where no session
exists yet) still get CSRF protection without any DB row.

The check is held by construction: `csrf_checked` is a dependency the session guards in
deps.py end with, and /login and /setup declare; webui/route_audit.py finds it in every
route's dependencies, and a test fails on a route that changes something without it.
"""

from __future__ import annotations

import secrets
import unicodedata
from datetime import datetime, timedelta, timezone

import bcrypt
from fastapi import HTTPException, Request, Response

SESSION_COOKIE_NAME = "omnichest_session"
CSRF_COOKIE_NAME = "omnichest_csrf"
#: What a press said, for the page it lands on (webui/notices.py).
SAID_COOKIE_NAME = "omnichest_said"
SESSION_LIFETIME = timedelta(days=30)
MIN_PASSWORD_LENGTH = 8

#: And the top, which is not this project's choice: bcrypt hashes at
#: most 72 bytes, and since `bcrypt` 5.0.0 it RAISES rather than
#: truncating. Every route that took a password answered "Internal
#: Server Error" to a passphrase user, or to 25 CJK characters - and the
#: anonymous one, POST /login, skipped the three-second floor and logged
#: a traceback per attempt while it was at it.
#:
#: BYTES, not characters, because that is what bcrypt counts: 72 ASCII
#: letters, or 24 emoji.
#:
#: Refused rather than pre-hashed: "Nobody sane would use such a long
#: password for such a tool, and if they do, they shouldn't." Silent
#: truncation - what bcrypt 4.x did - is the one answer that is not
#: available: it would log two different long passwords in as each
#: other.
MAX_PASSWORD_BYTES = 72


def password_too_long(password: str) -> bool:
    """Whether bcrypt will refuse this password (MAX_PASSWORD_BYTES)."""
    return len(password.encode("utf-8")) > MAX_PASSWORD_BYTES


def new_password_problem(password: str, confirm_password: str) -> str | None:
    """Why a new password, typed twice, cannot be used, or None. One rule
    for the first account, Admin / Users and the command line's
    `user password`."""
    if password != confirm_password:
        return "Passwords do not match."
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
    if password_too_long(password):
        return f"Password must be at most {MAX_PASSWORD_BYTES} bytes (bcrypt's limit)."
    return None


#: What a display name may not contain: controls, format characters (bidi
#: overrides, zero-width joiners), surrogates, private use and unassigned
#: code points - the set webui/pairing.py drops from a computer name, and
#: for the same reasons. A display name is shown in the Windows helper's
#: tooltip and saved to its config.json, where a NUL once crashed it at
#: every start.
_UNPRINTABLE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn"})

# The minimum wall-clock time a FAILED login takes. A floor, not an
# added delay - see routes_auth.post_login.
#
# Deliberately stateless: no per-IP counter, no window, and never a
# lockout, only a delay of 3 seconds after an unsuccessful attempt. That
# is not just simpler, it is the only shape that works here.
# architecture.md anticipates a reverse proxy, behind which every client
# shares one source IP, so an IP-keyed lockout is either shared by the
# whole household or bypassed by trusting a spoofable X-Forwarded-For.
# With no state there is no key to get wrong.
FAILED_LOGIN_FLOOR_SECONDS = 3.0


def display_name_problem(display_name: str) -> str | None:
    """Why a display name (already stripped) cannot be used, or None.

    Refused rather than cleaned: the name is also what its owner types
    to log in, and a name quietly rewritten on the way in is one its
    owner can no longer type. A browser never sends one of these
    characters from a text box; this is for a POST that did not come
    from one."""
    if not display_name:
        return "Display name is required."
    if any(unicodedata.category(ch) in _UNPRINTABLE_CATEGORIES for ch in display_name):
        return "Display name can only contain printable characters."
    return None


#: bcrypt's work factor for a newly stored password - its own library
#: default, named rather than left implicit so the test suite can lower it.
#: 12 costs ~186 ms a check on this server, which is the point in
#: production and pure cost in a test: the suite hashes and checks hundreds
#: of passwords, and under a parallel run that cost also pushed timing
#: tests past their thresholds. tests/conftest.py sets bcrypt's minimum, 4
#: (~1 ms), for the whole session, and pins this value.
#:
#: Checking a password reads the cost out of the stored hash, not from
#: here - so changing this changes only hashes written afterwards, and
#: every existing account keeps working.
BCRYPT_ROUNDS = 12


def hash_password(password: str) -> str:
    return bcrypt.hashpw(
        password.encode("utf-8"), bcrypt.gensalt(rounds=BCRYPT_ROUNDS)
    ).decode("utf-8")


def verify_password(password: str, password_hash: str | None) -> bool:
    if not password_hash:
        return False
    if password_too_long(password):
        # No stored hash can match one, since nothing over the limit is
        # ever hashed - so this is "wrong password", and the login page
        # says what it says for any wrong password, on the usual floor,
        # instead of raising ValueError into a 500.
        return False
    return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))


def new_token() -> str:
    return secrets.token_urlsafe(32)


def session_expiry_iso() -> str:
    return (datetime.now(timezone.utc) + SESSION_LIFETIME).isoformat()


def check_csrf(request: Request, submitted: str) -> None:
    """Compared with secrets.compare_digest, ON BYTES.

    The bytes matter. compare_digest raises TypeError for a str holding
    any non-ASCII character, and `submitted` arrives straight off a
    form - so comparing the strings would turn a failed CSRF check into
    a 500 for anyone who submitted, say, "tökén". Encoding both sides
    first is safe for arbitrary input.

    The emptiness guard stays ahead of it: a request with no CSRF cookie
    at all must still be a clean 403 rather than a comparison against
    None.
    """
    expected = request.cookies.get(CSRF_COOKIE_NAME)
    if not expected or not submitted or not secrets.compare_digest(
        submitted.encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(status_code=403, detail="CSRF check failed")


#: The methods that change nothing, which the check lets through.
_READS = frozenset({"GET", "HEAD"})


async def csrf_checked(request: Request) -> None:
    """The form's `csrf_token` against the cookie, on any request that is
    not a GET or a HEAD.

    FastAPI reads a route's form before it solves any dependency, and
    Starlette keeps what it read on the request, so this reads the same
    form the route's own fields are bound from; a route that takes no
    field has its form read here. A body that is not a form reads as an
    empty one, and is refused.
    """
    if request.method in _READS:
        return
    # A body that is no form - Import's file, sent as it is and read as it
    # arrives - brings its token in a header, which a page elsewhere cannot
    # set without this site's say. Its body is left unread: a form would be
    # read whole first, and Starlette spools a form's file to the temporary
    # folder.
    content_type = request.headers.get("content-type", "")
    header = request.headers.get("x-csrf-token")
    if header is not None and not content_type.startswith(("application/x-www-form-urlencoded", "multipart/")):
        submitted = header
    else:
        submitted = (await request.form()).get("csrf_token")
    check_csrf(request, submitted if isinstance(submitted, str) else "")


# --- cookies ---
#
# Every cookie this app issues is written HERE, and nowhere else. Before
# that item, six call sites across routes_auth.py, routes_library.py and
# the admin routers each spelled out the same argument list by hand, and
# three of those modules kept their own private copy of _csrf_token_for.
# That was survivable while the attributes were constants; it stopped
# being survivable the moment one of them became configurable, because a
# seventh call site written the old way would ship a non-Secure cookie
# into a proxied deployment and nothing would say so.
# tests/unit/test_webui_cookies.py fails if a set_cookie or delete_cookie
# appears anywhere else under webui/.


def _cookie_attributes(request: Request) -> dict[str, bool | str]:
    """The attributes every cookie below carries.

    `secure` is the configurable one (Config.secure_cookies,
    OMNICHEST_SECURE_COOKIES) - off by default, because architecture.md's
    "HTTP only" is still the design and a Secure cookie
    on a plain-HTTP install breaks every form POST with a 403 (see
    config.py). It applies to the CSRF cookie as well as the session
    one: they are set on the same requests and travel together, and a
    Secure session cookie beside a non-Secure CSRF cookie would leak the
    latter in cleartext for no benefit.

    Read off app state rather than through deps.get_config: deps.py
    imports from this module, so importing it back would be a cycle -
    and every caller already holds the Request anyway.
    """
    return {
        "httponly": True,
        "samesite": "lax",
        "secure": request.app.state.config.secure_cookies,
    }


def csrf_token_for(request: Request) -> str:
    """The csrf cookie's value if already set, otherwise a fresh one -
    computed before rendering so the token can go into both the page
    body (as a hidden form field) and the outgoing Set-Cookie header.

    A fresh one is minted once per request and kept on it: the Import page
    draws the pre-check report in Python and the page around it from a
    template, and a second mint would hand the two halves different
    tokens.
    """
    token = request.cookies.get(CSRF_COOKIE_NAME) or getattr(request.state, "csrf_token", None)
    if not token:
        token = request.state.csrf_token = new_token()
    return token


def set_csrf_cookie(request: Request, response: Response, token: str) -> None:
    response.set_cookie(CSRF_COOKIE_NAME, token, **_cookie_attributes(request))


def set_session_cookie(request: Request, response: Response, token: str) -> None:
    response.set_cookie(SESSION_COOKIE_NAME, token, **_cookie_attributes(request))


def set_said_cookie(request: Request, response: Response, token: str, path: str, max_age: int) -> None:
    """What a press said, waiting for the page `path`
    (webui/notices.py): scoped to that page and short-lived."""
    response.set_cookie(SAID_COOKIE_NAME, token, max_age=max_age, path=path, **_cookie_attributes(request))


def clear_said_cookie(request: Request, response: Response, path: str) -> None:
    """The page `path` took what a press said: its cookie goes."""
    response.delete_cookie(SAID_COOKIE_NAME, path=path, **_cookie_attributes(request))


def clear_session_cookie(request: Request, response: Response) -> None:
    """Logout.

    The attributes are consistency, not a fix: a browser matches the
    clearing cookie to the stored one on name/domain/path, and ignores
    the rest, so logout worked before this and works after it. They are
    here so that one function answers "what does a cookie from this app
    look like" for every cookie, including the empty one.
    """
    response.delete_cookie(SESSION_COOKIE_NAME, **_cookie_attributes(request))
