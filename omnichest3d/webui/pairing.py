"""Pairing a client computer with an account (architecture.md, "Client
computers and API keys"): the codes, the key, and the name a helper
reports.

Constants and pure functions only, so both routers and deps.py can use it
without importing each other. The routes read the constants as
`pairing.NAME` rather than importing them by name, which is what lets a
test shrink the cap or the lifetime with monkeypatch.

The flow is RFC 8628's device-code grant, cut down to what a household
LAN needs: the helper gets a secret device code and a short user code,
a logged-in person types the user code into /computers and confirms,
and the helper's next poll swaps the device code for its API key.
"""

from __future__ import annotations

import hashlib
import secrets
import unicodedata
from datetime import datetime, timedelta, timezone

from omnichest3d.library_db import CLIENT_COMPUTER_NAME_MAX
from omnichest3d.webui.auth import new_token

# How long a pairing waits for someone to type its code and for the
# helper to collect its key, counted from when the helper asked.
PAIRING_LIFETIME = timedelta(minutes=10)
# What the helper is told to wait between polls.
POLL_INTERVAL_SECONDS = 2
# Live pairings allowed at once, across the whole server. Asking for one
# needs no login, so this is what stops a flood from filling the table;
# it is global because nothing here keeps per-address state.
MAX_PENDING_PAIRINGS = 20
# A helper's visit is written down at most this often, unless it comes
# from a new address.
LAST_SEEN_THROTTLE = timedelta(seconds=60)
# RFC 8628 section 6.1's alphabet: no vowels (so no words), and none of
# 0/O or 1/I to confuse. 20 ** 8 codes.
USER_CODE_ALPHABET = "BCDFGHJKLMNPQRSTVWXZ"
USER_CODE_LENGTH = 8
# Marks a leaked key as an OmniChest 3D key in a log or a secret scanner.
API_KEY_PREFIX = "omnichest_"
FALLBACK_COMPUTER_NAME = "Unnamed computer"
# The longest device code or key accepted, long before hashing it.
MAX_SECRET_LENGTH = 256
# The longest text worth normalising as a typed user code.
_MAX_TYPED_CODE_LENGTH = 64

# Unicode categories removed from a reported name: controls, format
# characters (bidi overrides and zero-width characters among them, which
# could fake a name on the confirmation page), surrogates, private use,
# and unassigned code points.
_DROPPED_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn"})


def new_user_code() -> str:
    return "".join(secrets.choice(USER_CODE_ALPHABET) for _ in range(USER_CODE_LENGTH))


def normalize_user_code(typed: str) -> str | None:
    """The stored form of a typed code, or None if it cannot be one.

    Case, spaces and the dash are forgiven, since people copy the code
    off another screen; anything else is not.
    """
    if len(typed) > _MAX_TYPED_CODE_LENGTH:
        return None
    code = "".join(typed.split()).replace("-", "").upper()
    if len(code) != USER_CODE_LENGTH or any(ch not in USER_CODE_ALPHABET for ch in code):
        return None
    return code


def format_user_code(code: str) -> str:
    """BCDFGHJK as BCDF-GHJK, the way it is shown."""
    half = USER_CODE_LENGTH // 2
    return f"{code[:half]}-{code[half:]}"


def new_device_code() -> str:
    return new_token()


def new_api_key() -> str:
    return API_KEY_PREFIX + new_token()


def hash_secret(secret: str) -> str:
    """SHA-256 hex. Enough for a random 256-bit secret, which cannot be
    guessed offline; bcrypt would add nothing but a cost on every request,
    and would rule out finding the row by its hash."""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def clean_text(raw: str, max_length: int) -> str:
    """Text a helper reported, made safe to show and store.

    NFC-normalised, whitespace of any kind collapsed to single spaces,
    the categories above removed, trimmed, and cut to `max_length`. May
    return "". Used for computer names and, by the relay, for slicer
    names and versions and the detail of a helper's result.
    """
    text = unicodedata.normalize("NFC", raw)
    kept = []
    for ch in text:
        if ch.isspace():
            kept.append(" ")
        elif unicodedata.category(ch) not in _DROPPED_CATEGORIES:
            kept.append(ch)
    collapsed = " ".join("".join(kept).split())
    return collapsed[:max_length].rstrip()


def clean_computer_name(raw: str) -> str:
    """A reported or typed name made safe to show and store, cut to
    CLIENT_COMPUTER_NAME_MAX. May return "", which callers treat as
    "no name" - the helper's pairing falls back to FALLBACK_COMPUTER_NAME,
    and a rename is refused.
    """
    return clean_text(raw, CLIENT_COMPUTER_NAME_MAX)


def pairing_expiry_iso() -> str:
    return (datetime.now(timezone.utc) + PAIRING_LIFETIME).isoformat()


def seen_threshold_iso() -> str:
    return (datetime.now(timezone.utc) - LAST_SEEN_THROTTLE).isoformat()
