"""A stand-in for the client helper, for checking pairing and the relay
against a live server (architecture.md, "Client computers and API keys"
and "The helper relay").

The real helper is a Go program that runs only on Windows (helper/), so
on this server this plays its part over the same JSON API:

    .venv/bin/python tools/fake_helper.py pair --name "My PC" --key-file /tmp/key
    .venv/bin/python tools/fake_helper.py whoami --key-file /tmp/key
    .venv/bin/python tools/fake_helper.py relay --key-file /tmp/key \\
        --slicer prusaslicer:fdm:stl,3mf --slicer chitubox:resin:stl

`relay` waits for work like a helper and answers every request. It has a
folder for every library the server lists, each the server's own path, so
an open succeeds when the file exists on THIS machine - run it on the
server - and `--fail CODE` answers every open with that failure instead.
A request for a library it has no folder for is answered `not_mapped`,
as the real helper answers it. On an admin's key it has a folder for the
download folder too, the server's own path again, and on any key one for
each print folder.

`e2e` runs the scripted end-to-end check steps 1 and 2 were verified
with, playing the browser as well:

    OMNICHEST_E2E_PASSWORD=... .venv/bin/python tools/fake_helper.py e2e \\
        --user admin --log-file server.log

The password comes from the environment, never a command-line argument
that would land in shell history. A key is only ever written to a file
readable by its owner, never printed. `e2e` pairs, overwrites, renames
and revokes computers of its own, and revokes them again if a step fails.
It sets addresses with X-Forwarded-For, which the server only believes
from 127.0.0.1 - so keep --base on 127.0.0.1, not localhost.
"""

from __future__ import annotations

import argparse
import html
import os
import re
import secrets
import sys
import threading
import time
from pathlib import Path

import httpx

API = "/api/helper/v1"


class CheckFailed(Exception):
    pass


def _check(condition: bool, what: str) -> None:
    if not condition:
        raise CheckFailed(what)
    print(f"  ok  {what}")


def _helper(base: str) -> httpx.Client:
    return httpx.Client(base_url=base, timeout=30.0)


def _start(helper: httpx.Client, name: str) -> httpx.Response:
    return helper.post(f"{API}/pairings", json={"computer_name": name})


def _poll(helper: httpx.Client, device_code: str) -> httpx.Response:
    return helper.post(f"{API}/pairings/poll", json={"device_code": device_code})


def _whoami(helper: httpx.Client, key: str | None, **headers) -> httpx.Response:
    if key is not None:
        headers["Authorization"] = f"Bearer {key}"
    return helper.get(f"{API}/whoami", headers=headers)


def _write_key(path: Path, key: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key + "\n")


# --- pair / whoami -------------------------------------------------------


def cmd_pair(args) -> int:
    with _helper(args.base) as helper:
        resp = _start(helper, args.name)
        if resp.status_code != 201:
            print(f"refused: {resp.status_code} {resp.text}")
            return 1
        started = resp.json()
        print(f"Open {args.base}{started['verification_path']} and type the code {started['user_code']}")
        deadline = time.monotonic() + started["expires_in"]
        while time.monotonic() < deadline:
            time.sleep(started["interval"])
            polled = _poll(helper, started["device_code"])
            if polled.status_code == 404:
                print("The pairing expired or was withdrawn.")
                return 1
            body = polled.json()
            if body["status"] == "paired":
                _write_key(Path(args.key_file), body["api_key"])
                print(f"Paired as {body['computer']['name']!r} with {body['user']['display_name']}'s account.")
                print(f"The key is in {args.key_file}.")
                return 0
        print("The pairing expired.")
        return 1


def cmd_whoami(args) -> int:
    key = Path(args.key_file).read_text().strip()
    with _helper(args.base) as helper:
        resp = _whoami(helper, key)
        print(resp.status_code, resp.text)
        return 0 if resp.status_code == 200 else 1


# --- relay -----------------------------------------------------------------


def _slicer(spec: str) -> dict:
    """prusaslicer:fdm:stl,3mf -> a reported slicer."""
    slicer_id, technology, formats = spec.split(":")
    return {
        "id": slicer_id,
        "name": slicer_id,
        "version": "fake",
        "technologies": technology.split("+"),
        "formats": formats.split(","),
    }


def _libraries(who: dict) -> list[dict]:
    """The server's libraries as whoami lists them - {root, label} - or the
    one a server from before the list names."""
    server = who["server"]
    return server.get("libraries") or [{"root": server["library_root"], "label": Path(server["library_root"]).name}]


class FakeHelper:
    """Waits for work and answers it, on a thread of its own. `address`,
    `fail` and `library_roots` may be changed between waits; `handled`
    records every request it was given."""

    def __init__(
        self,
        base: str,
        key: str,
        slicers: list[dict],
        library_roots: list[str],
        address: str | None = None,
        downloads_root: str | None = None,
        print_roots: list[str] | None = None,
    ):
        self.client = httpx.Client(base_url=base, timeout=60.0)
        self.key = key
        self.slicers = slicers
        # A folder for each - the server's own path, since this runs on
        # the server.
        self.library_roots = list(library_roots)
        self.downloads_root = downloads_root
        self.print_roots = list(print_roots or [])
        self.address = address
        self.fail: str | None = None
        self.handled: list[dict] = []
        self.statuses: list[int] = []
        self.revoked = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def _headers(self) -> dict:
        headers = {"Authorization": f"Bearer {self.key}"}
        if self.address:
            headers["X-Forwarded-For"] = self.address
        return headers

    def state(self) -> dict:
        return {
            "helper": {
                "version": "fake-1",
                "platform": "fake",
                "kinds": [
                    "open", "identify", "open_folder", "open_models", "show_file", "open_downloads", "show_print",
                ],
            },
            "slicers": self.slicers,
            "libraries": [{"root": root} for root in self.library_roots],
            "downloads": {"root": self.downloads_root},
            "prints": [{"root": root} for root in self.print_roots],
            # What a helper from before the list sent, for a server from
            # before it.
            "library": {"root": self.library_roots[0] if self.library_roots else None},
        }

    def run(self) -> None:
        while True:
            try:
                resp = self.client.post(f"{API}/wait", json=self.state(), headers=self._headers())
            except httpx.HTTPError as exc:
                print(f"  (wait failed: {exc}; retrying)")
                time.sleep(2)
                continue
            self.statuses.append(resp.status_code)
            if resp.status_code == 401:
                self.revoked.set()
                return
            if resp.status_code != 200:
                time.sleep(int(resp.headers.get("retry-after", "2")))
                continue
            for request in resp.json()["requests"]:
                self.answer(request)

    def answer(self, request: dict) -> None:
        self.handled.append(request)
        body: dict = {"ok": True}
        # A print may be in a library or in a print folder.
        roots = self.library_roots + (self.print_roots if request["kind"] == "show_print" else [])
        if request["kind"] == "open_downloads":
            if request["library_root"] != self.downloads_root:
                detail = "no folder is set for the server's download folder"
                body = {"ok": False, "error": "not_mapped", "detail": detail}
            elif self.fail:
                body = {"ok": False, "error": self.fail, "detail": self.downloads_root}
            elif not Path(self.downloads_root).is_dir():
                body = {"ok": False, "error": "not_found", "detail": self.downloads_root}
        elif request["kind"] != "identify" and request["library_root"] not in roots:
            body = {
                "ok": False,
                "error": "not_mapped",
                "detail": f"no folder is set for the server's library {request['library_root']}",
            }
        elif request["kind"] in ("open", "open_folder", "show_file", "show_print"):
            local = Path(request["library_root"], *request["path"])
            there = local.is_dir() if request["kind"] == "open_folder" else local.is_file()
            if self.fail:
                body = {"ok": False, "error": self.fail, "detail": str(local)}
            elif not there:
                body = {"ok": False, "error": "not_found", "detail": str(local)}
        elif request["kind"] == "open_models":
            # All or nothing, like the real one: the first file missing
            # stops the lot.
            files = [Path(request["library_root"], *model["path"]) for model in request["models"]]
            missing = next((local for local in files if not local.is_file()), None)
            if self.fail:
                body = {"ok": False, "error": self.fail, "detail": str(files[0])}
            elif missing is not None:
                body = {"ok": False, "error": "not_found", "detail": f"{missing.name}: {missing}"}
        print(f"  helper: {request['kind']} {request['id']} -> {'ok' if body['ok'] else body['error']}")
        self.client.post(f"{API}/requests/{request['id']}/result", json=body, headers=self._headers())


def cmd_relay(args) -> int:
    key = Path(args.key_file).read_text().strip()
    with _helper(args.base) as client:
        who = _whoami(client, key)
        if who.status_code != 200:
            print(f"the key does not work: {who.status_code}")
            return 1
        libraries = _libraries(who.json())
    slicers = [_slicer(spec) for spec in args.slicer] or [_slicer("prusaslicer:fdm:stl,3mf,obj")]
    downloads = (who.json()["server"].get("downloads") or {}).get("root")
    prints = [folder["root"] for folder in who.json()["server"].get("prints") or []]
    fake = FakeHelper(
        args.base,
        key,
        slicers,
        [library["root"] for library in libraries],
        address=args.address,
        downloads_root=downloads,
        print_roots=prints,
    )
    fake.fail = args.fail
    names = ", ".join(f"{library['label']} ({library['root']})" for library in libraries)
    print(f"Waiting for work as {who.json()['computer']['name']!r}, libraries {names}. Ctrl-C to stop.")
    try:
        fake.run()
    except KeyboardInterrupt:
        return 0
    print("The key was revoked.")
    return 1


# --- e2e -------------------------------------------------------------------


def _csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def _login(browser: httpx.Client, user: str, password: str) -> None:
    csrf = _csrf(browser.get("/login").text)
    resp = browser.post("/login", data={"display_name": user, "password": password, "csrf_token": csrf})
    _check(resp.status_code == 303, f"the browser logs in as {user}")


def _token(browser: httpx.Client) -> str:
    return _csrf(browser.get("/computers").text)


def _computer_id(html: str, name: str) -> int | None:
    # partials/computer_name_field.html: the cell's id, its form, the CSRF
    # input, then the name box.
    pattern = (
        r'id="computer-(\d+)-name"[^>]*>\s*<form[^>]*>\s*<input[^>]*>\s*'
        rf'<input[^>]*value="{re.escape(name)}"'
    )
    match = re.search(pattern, html)
    return int(match.group(1)) if match else None


def _pair_through_the_page(helper, browser, name, *, replace_expected=False):
    started = _start(helper, name)
    _check(started.status_code == 201, f"a pairing for {name!r} starts (201)")
    _check(started.headers.get("cache-control") == "no-store", "the pairing response is not cached")
    _check("set-cookie" not in started.headers, "the API sets no cookie")
    body = started.json()
    _check(_poll(helper, body["device_code"]).json()["status"] == "pending", "polling answers pending")

    typed = body["user_code"].lower().replace("-", " ")
    page = browser.post("/computers/pair", data={"user_code": typed, "csrf_token": _token(browser)})
    _check(page.status_code == 200 and "Pair this computer?" in page.text, "the typed code shows the confirmation")
    _check(name in page.text, "the confirmation names the computer")
    _check("127.0.0.1" in page.text, "the confirmation shows the address it asked from")
    _check(_poll(helper, body["device_code"]).json()["status"] == "pending", "seeing the confirmation approves nothing")
    offered = re.findall(r'name="replace_computer_id" value="(\d+)"', page.text)
    _check(bool(offered) == replace_expected, f"an overwrite is {'offered' if replace_expected else 'not offered'}")
    return body, page, offered


def cmd_e2e(args) -> int:
    password = os.environ.get("OMNICHEST_E2E_PASSWORD")
    if not password:
        sys.exit("set OMNICHEST_E2E_PASSWORD in the environment")
    name = f"E2E-FAKE-HELPER-{secrets.token_hex(3)}"
    secrets_seen: list[tuple[str, str]] = []
    created_id: int | None = None
    relay_created: dict[str, int] = {}
    helper = _helper(args.base)
    browser = httpx.Client(base_url=args.base, timeout=30.0)
    try:
        print("1. A key is required")
        resp = _whoami(helper, None)
        _check(resp.status_code == 401 and resp.headers.get("www-authenticate") == "Bearer", "no key: 401 Bearer")
        _check(_whoami(helper, "omnichest_nope").status_code == 401, "a wrong key: 401")

        print("2-3. Logging in, and a wrong code")
        _login(browser, args.user, password)
        started = time.monotonic()
        wrong = browser.post("/computers/pair", data={"user_code": "BBBB-BBBB", "csrf_token": _token(browser)})
        elapsed = time.monotonic() - started
        _check(wrong.status_code == 400, "a wrong code: 400")
        _check(elapsed >= 2.9, f"a wrong code waits out the floor ({elapsed:.2f} s)")

        print("4-5. Pairing")
        body, _, _ = _pair_through_the_page(helper, browser, name)
        secrets_seen.append(("the first device code", body["device_code"]))
        confirm = browser.post(
            "/computers/pair/confirm", data={"user_code": body["user_code"], "csrf_token": _token(browser)}
        )
        _check(confirm.status_code == 303, "confirming redirects (303)")
        _check(confirm.headers.get("location") == "/computers?paired=1", "to the paired notice")
        paid = _poll(helper, body["device_code"])
        _check(paid.status_code == 200 and paid.json()["status"] == "paired", "the next poll pays out the key")
        paid = paid.json()
        key = paid["api_key"]
        secrets_seen.append(("the first key", key))
        created_id = paid["computer"]["id"]
        _check(paid["user"]["display_name"].lower() == args.user.lower(), "the key belongs to the confirming account")
        print(f"      (role: {paid['user']['role']})")
        _check(_poll(helper, body["device_code"]).status_code == 404, "a second poll: 404")

        print("6. The key, and nothing else")
        who = _whoami(helper, key, **{"X-Forwarded-For": "192.0.2.7"})
        _check(who.status_code == 200 and who.json()["computer"]["name"] == name, "whoami names the computer")
        _check(browser.get(f"{API}/whoami").status_code == 401, "a browser session is not a key")
        key_only = helper.get("/computers", headers={"Authorization": f"Bearer {key}"})
        _check(key_only.status_code == 303 and key_only.headers.get("location") == "/login", "a key is not a login")

        print("7. The page")
        page = browser.get("/computers").text
        _check(_computer_id(page, name) == created_id, "the computer is listed")
        _check(key not in page and body["device_code"] not in page, "the page shows no secret")
        seen_from = "192.0.2.7" if "at 192.0.2.7" in page else "127.0.0.1" if "at 127.0.0.1" in page else "?"
        print(f"      (last seen recorded from {seen_from}; X-Forwarded-For was sent as 192.0.2.7)")

        print("8. Re-pairing the same name, overwriting")
        body2, _, offered = _pair_through_the_page(helper, browser, name, replace_expected=True)
        secrets_seen.append(("the second device code", body2["device_code"]))
        _check(offered == [str(created_id)], "the offered entry is this computer")
        confirm = browser.post(
            "/computers/pair/confirm",
            data={"user_code": body2["user_code"], "replace_computer_id": offered[0], "csrf_token": _token(browser)},
        )
        _check(confirm.status_code == 303, "confirming the overwrite redirects")
        paid2 = _poll(helper, body2["device_code"]).json()
        key2 = paid2["api_key"]
        secrets_seen.append(("the second key", key2))
        _check(paid2["computer"]["id"] == created_id, "the same entry got the new key")
        _check(_whoami(helper, key).status_code == 401, "the old key stopped working")
        _check(_whoami(helper, key2).status_code == 200, "the new key works")
        page = browser.get("/computers").text
        _check(page.count(f'value="{name}"') == 1, "the page still lists one entry")

        print("9. Renaming")
        renamed = f"{name} renamed"
        resp = browser.post(
            f"/computers/{created_id}/name",
            data={"name": renamed, "csrf_token": _token(browser)},
            headers={"HX-Request": "true"},
        )
        _check(resp.status_code == 200 and "<html" not in resp.text, "htmx gets the cell only")
        _check(f'value="{renamed}"' in resp.text, "with the new name")
        _check(_whoami(helper, key2).json()["computer"]["name"] == renamed, "whoami shows the new name")

        print("10. Revoking")
        resp = browser.post(f"/computers/{created_id}/revoke", data={"csrf_token": _token(browser)})
        _check(resp.status_code == 303 and resp.headers.get("location") == "/computers?revoked=1", "revoke redirects")
        created_id = None
        _check(_whoami(helper, key2).status_code == 401, "the key stopped working")
        _check(renamed not in browser.get("/computers").text, "the computer is gone from the page")

        relay_keys = _relay_e2e(args, helper, browser, password, relay_created)
        secrets_seen.extend(relay_keys)

        if args.log_file:
            print("23. The log")
            log = Path(args.log_file).read_text(errors="replace")
            for label, secret in secrets_seen:
                _check(secret not in log, f"{label} is not in {args.log_file}")
        print("PASSED")
        return 0
    except CheckFailed as failure:
        print(f"FAILED: {failure}")
        return 1
    finally:
        leftovers = {name: created_id} if created_id is not None else {}
        leftovers.update(relay_created)
        for left_name, left_id in leftovers.items():
            try:
                browser.post(f"/computers/{left_id}/revoke", data={"csrf_token": _token(browser)})
                print(f"  (cleaned up: revoked computer {left_id})")
            except Exception as exc:  # noqa: BLE001 - best effort, the failure above is what matters
                print(f"  (clean-up failed: {exc}; revoke {left_name!r} on /computers by hand)")
        try:
            browser.post("/logout", data={"csrf_token": _token(browser)})
        except Exception:  # noqa: BLE001 - logging out is a courtesy
            pass
        helper.close()
        browser.close()


HTMX = {"HX-Request": "true"}
HOME = "192.0.2.10"
ELSEWHERE = "192.0.2.11"


def _pair_new(helper, browser, name) -> tuple[int, str]:
    body, _, _ = _pair_through_the_page(helper, browser, name)
    browser.post("/computers/pair/confirm", data={"user_code": body["user_code"], "csrf_token": _token(browser)})
    paid = _poll(helper, body["device_code"]).json()
    _check(paid["status"] == "paired", f"{name} is paired")
    return paid["computer"]["id"], paid["api_key"]


def _settle(browser, response: httpx.Response, seconds: float = 40.0) -> str:
    """Follow a status line's own poll until it stops polling."""
    html = response.text
    deadline = time.monotonic() + seconds
    while (match := re.search(r'hx-get="(/open-requests/[^"]+)"', html)) and time.monotonic() < deadline:
        time.sleep(0.5)
        html = browser.get(match.group(1), headers=HTMX).text
    return html


def _until(condition, what: str, seconds: float = 10.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise CheckFailed(f"timed out waiting until {what}")
        time.sleep(0.3)


def _find_openable_model(browser, open_as) -> tuple[int, int, httpx.Response]:
    """Open the first model the fake PrusaSlicer accepts, found the way a
    person would: the packs list, then a pack's download links."""
    packs = list(dict.fromkeys(re.findall(r'href="/packs/(\d+)"', browser.get("/packs").text)))
    for pack_id in packs[:10]:
        page = browser.get(f"/packs/{pack_id}").text
        for model_id in list(dict.fromkeys(re.findall(rf'/packs/{pack_id}/download/(\d+)"', page)))[:10]:
            resp = open_as(int(pack_id), int(model_id))
            if "does not open" not in resp.text:
                return int(pack_id), int(model_id), resp
    raise CheckFailed("no model in the first ten packs could be opened")


def _one_model_per_library(
    browser, open_as, fake: FakeHelper, libraries: list[dict]
) -> dict[str, tuple[int, int, str]]:
    """root -> (pack, model, the settled status line) for a model opened in
    each library: packs from the packs list, page by page, a model of each
    in turn, until every library has one. Which library a pack is in is
    read off the request it queued - the root it was sent under. A pack
    whose page names a library already opened from is passed over, so a
    library whose packs only start pages in - a large one beside stl_lib -
    is reached without opening a model in every pack before."""
    found: dict[str, tuple[int, int, str]] = {}
    labels = {library["label"]: library["root"] for library in libraries}
    seen: set[str] = set()
    for number in range(1, 400):
        listing = browser.get("/packs", params={"page": number})
        packs = [p for p in dict.fromkeys(re.findall(r'href="/packs/(\d+)"', listing.text)) if p not in seen]
        if listing.status_code != 200 or not packs:
            break
        for pack_id in packs:
            seen.add(pack_id)
            page = browser.get(f"/packs/{pack_id}").text
            named = re.search(r'<p class="pack-library">Library: <a [^>]*>([^<]+)</a>', page)
            if named is not None and labels.get(html.unescape(named.group(1))) in found:
                continue
            for model_id in list(dict.fromkeys(re.findall(rf'/packs/{pack_id}/download/(\d+)"', page)))[:3]:
                before = len(fake.handled)
                resp = open_as(int(pack_id), int(model_id))
                if "does not open" in resp.text or "/open-requests/" not in resp.text:
                    continue
                final = _settle(browser, resp)
                if len(fake.handled) > before:
                    found.setdefault(fake.handled[-1]["library_root"], (int(pack_id), int(model_id), final))
                break
            if all(library["root"] in found for library in libraries):
                return found
    return found


def _relay_e2e(args, helper, browser, password, created: dict[str, int]) -> list[tuple[str, str]]:
    """Steps 12-22: two fake helpers, a browser at a made-up address, and
    every way a click can go."""
    name_a = f"E2E-RELAY-A-{secrets.token_hex(3)}"
    name_b = f"E2E-RELAY-B-{secrets.token_hex(3)}"
    print("12. The relay: pairing two helpers")
    id_a, key_a = _pair_new(helper, browser, name_a)
    created[name_a] = id_a
    id_b, key_b = _pair_new(helper, browser, name_b)
    created[name_b] = id_b
    libraries = _libraries(_whoami(helper, key_a).json())
    roots = [library["root"] for library in libraries]
    _check(bool(roots), f"whoami names the libraries ({', '.join(roots)})")
    slicers = [_slicer("prusaslicer:fdm:stl,3mf,obj,step,stp"), _slicer("chitubox:resin:stl,chitubox")]
    fake_a = FakeHelper(args.base, key_a, slicers, roots, address=HOME)
    fake_b = FakeHelper(args.base, key_b, slicers, roots, address=ELSEWHERE)
    fake_a.thread.start()
    fake_b.thread.start()

    # A second login, at its own address: its own session, so its choice
    # of computer is its own too.
    here = httpx.Client(base_url=args.base, timeout=30.0, headers={"X-Forwarded-For": HOME})
    try:
        _login(here, args.user, password)

        def open_as(pack_id, model_id, slicer="prusaslicer"):
            return here.post(
                f"/packs/{pack_id}/open/{model_id}",
                data={"slicer": slicer, "csrf_token": _token(here)},
                headers=HTMX,
            )

        def choose(value):
            return here.post(
                "/computers/this-browser", data={"computer": value, "csrf_token": _token(here)}, headers=HTMX
            )

        print("13. Both helpers are running")
        _until(lambda: f"at {ELSEWHERE}" in here.get("/computers").text, "both helpers show as running")
        page = here.get("/computers").text
        _check(f"at {HOME}" in page and f"at {ELSEWHERE}" in page, "each is shown at its own address")
        _check("prusaslicer fake" in page and "chitubox fake" in page, "with the slicers it reported")
        _check(f"Models open on {name_a}, matched by this browser" in page, "this browser matches helper A")

        print("14. Identify")
        resp = here.post(f"/computers/{id_a}/identify", data={"csrf_token": _token(here)}, headers=HTMX)
        _check(f"{name_a} answered" in _settle(here, resp), "helper A answers")
        _check(fake_a.handled[-1]["browser_address"] == HOME, "and is told the browser's address")

        print("15. Opening a real model")
        pack_id, model_id, resp = _find_openable_model(here, open_as)
        final = _settle(here, resp)
        _check(f"in prusaslicer on {name_a}." in final, f"the model opened on A (pack {pack_id}, model {model_id})")
        opened = fake_a.handled[-1]
        _check(opened["kind"] == "open" and opened["model"]["id"] == model_id, "A was given that model")
        _check(Path(opened["library_root"], *opened["path"]).is_file(), "and its path exists under the root")
        _check(not any(r["kind"] == "open" for r in fake_b.handled), "B was given nothing")

        print("15b. A model in each library")
        if len(libraries) < 2:
            print("  (one library: nothing more to try)")
        else:
            by_root = _one_model_per_library(here, open_as, fake_a, libraries)
            for library in libraries:
                found = by_root.get(library["root"])
                _check(found is not None, f"a model in {library['label']} was sent under its own root")
                _check(f"on {name_a}." in found[2], f"and opened on A from {library['label']}")
            # A helper with a folder for the first library only.
            fake_a.library_roots = roots[:1]
            _settle(here, here.post(f"/computers/{id_a}/identify", data={"csrf_token": _token(here)}, headers=HTMX))
            other = libraries[1]
            refused = open_as(*by_root[other["root"]][:2])
            _check(
                f"helper has no folder set for {other['label']}." in refused.text.replace("&#39;", "'"),
                f"a helper with no folder for {other['label']} is refused by name",
            )
            fake_a.library_roots = roots
            _settle(here, here.post(f"/computers/{id_a}/identify", data={"csrf_token": _token(here)}, headers=HTMX))

        print("16. The Open menu, driven the way a person does")
        page = here.get(f"/packs/{pack_id}").text
        link = re.search(rf'hx-get="(/packs/{pack_id}/models/{model_id}/open-menu[^"]*)"', page)
        _check(link is not None, "the row offers an Open link")
        menu = here.get(link.group(1), headers=HTMX).text
        action = re.search(r'<form class="inline-form" method="post" action="([^"]+)"', menu)
        offered = re.findall(r'name="slicer" value="([^"]+)"', menu)
        _check(action is not None and bool(offered), f"the menu offers {', '.join(offered) or 'nothing'}")
        before = len(fake_a.handled)
        clicked = here.post(
            action.group(1), data={"slicer": offered[0], "csrf_token": _csrf(menu)}, headers=HTMX
        )
        _check(f"in {offered[0]} on {name_a}." in _settle(here, clicked), "the menu's own button opened it")
        _check(len(fake_a.handled) == before + 1, "and A was given it")

        print("17. A failure")
        fake_a.fail = "launch_failed"
        final = _settle(here, open_as(pack_id, model_id))
        _check(f"{name_a} could not open" in final and "the slicer did not start" in final, "the failure is shown")
        fake_a.fail = None

        print("18. Open folder, from the pack page's own button")
        page = here.get(f"/packs/{pack_id}").text
        # By its action: the mark buttons' forms come first on the page.
        form = re.search(rf'action="(/packs/{pack_id}/open-folder)"', page)
        _check(form is not None, "the pack page offers Open folder")
        _check("Copy local path" not in page, "and no longer the retired Copy local path")
        before = len(fake_a.handled)
        clicked = here.post(form.group(1), data={"csrf_token": _csrf(page)}, headers=HTMX)
        final = _settle(here, clicked)
        _check(f"in Explorer on {name_a}." in final, "the folder opened on A")
        shown = fake_a.handled[before]
        _check(shown["kind"] == "open_folder" and shown["pack"]["id"] == pack_id, "A was given that pack")
        folder = Path(shown["library_root"], *shown["path"])
        _check(folder.is_dir() and len(shown["path"]) == 2, f"a pack folder under the root: {folder}")
        _check(Path(opened["library_root"], *opened["path"]).is_relative_to(folder), "the one holding the model")

        print("18b. Its folder, from the model's own menu")
        menu = here.get(f"/packs/{pack_id}/models/{model_id}/open-menu", headers=HTMX).text
        form = re.search(rf'action="(/packs/{pack_id}/show/{model_id})"', menu)
        _check(form is not None, "the model's menu offers Its folder")
        before = len(fake_a.handled)
        clicked = here.post(form.group(1), data={"csrf_token": _csrf(menu)}, headers=HTMX)
        final = _settle(here, clicked)
        _check("Opened the folder of" in final and f"on {name_a}." in final, "its folder opened on A")
        shown = fake_a.handled[before]
        _check(shown["kind"] == "show_file" and shown["path"] == opened["path"], "A was given the model's own file")

        print("19. Open selected, from the pack page's bar")
        page = here.get(f"/packs/{pack_id}").text
        menu_url = re.search(rf'hx-get="(/packs/{pack_id}/open-menu)"', page)
        _check(menu_url is not None, "the pack page's bar offers Open…")
        in_pack = list(dict.fromkeys(re.findall(rf'/packs/{pack_id}/download/(\d+)"', page)))
        # The ticks a person would make: models prusaslicer reads, up to three.
        ids = []
        for candidate in in_pack[:20]:
            one = here.get(menu_url.group(1), params={"ids": [candidate]}, headers=HTMX).text
            if 'name="slicer" value="prusaslicer"' in one:
                ids.append(candidate)
            if len(ids) == 3:
                break
        menu = here.get(menu_url.group(1), params={"ids": ids}, headers=HTMX).text
        forms = re.findall(r"<form.*?</form>", menu, re.S)
        chosen = next((f for f in forms if 'name="slicer" value="prusaslicer"' in f), None)
        _check(chosen is not None, f"the menu offers prusaslicer for all {len(ids)} of them")
        data: dict[str, list[str]] = {}
        for field, value in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', chosen):
            data.setdefault(field, []).append(value)
        before = len(fake_a.handled)
        clicked = here.post(re.search(r'hx-post="([^"]+)"', chosen).group(1), data=data, headers=HTMX)
        final = _settle(here, clicked)
        _check("Opened" in final and f"in prusaslicer on {name_a}." in final, "they opened on A")
        _check(len(fake_a.handled) == before + 1, "as ONE request, whatever their number")
        job = fake_a.handled[before]
        _check(job["kind"] == "open_models", "of the kind for several models")
        _check({str(m["id"]) for m in job["models"]} == set(ids), "carrying every ticked model")
        _check(
            all(Path(job["library_root"], *m["path"]).is_relative_to(folder) for m in job["models"]),
            "each one a file in that pack's folder",
        )
        if len(in_pack) > 10:
            over = here.post(
                f"/packs/{pack_id}/open-selected",
                data={"ids": in_pack[:11], "slicer": "prusaslicer", "csrf_token": _csrf(page)},
                headers=HTMX,
            )
            _check("Up to 10 models open at once, and 11 are selected." in over.text, "eleven are refused")
            _check(len(fake_a.handled) == before + 1, "and nothing was queued")
        else:
            print(f"  (the pack has {len(in_pack)} models on its page, too few to try eleven)")

        print("20. A shared address")
        fake_b.address = HOME
        resp = here.post(f"/computers/{id_b}/identify", data={"csrf_token": _token(here)}, headers=HTMX)
        _settle(here, resp)  # B answers, then waits again - from the new address
        _until(lambda: f"at {ELSEWHERE}" not in here.get("/computers").text, "B waits from the shared address")
        resp = open_as(pack_id, model_id)
        _check("Several computers with the helper running share" in resp.text, "the open asks which computer")

        print("21. Choosing a computer for this browser")
        _check(f"Models open on {name_b}, chosen for this browser." in choose(str(id_b)).text, "B is chosen")
        before = len(fake_b.handled)
        other = "chitubox" if opened["model"]["format"] == "stl" else "prusaslicer"
        final = _settle(here, open_as(pack_id, model_id, slicer=other))
        _check(f"in {other} on {name_b}." in final, "the model opened on B")
        _check(len(fake_b.handled) == before + 1, "B was given it")
        _check("set to open models on no computer" in choose("none").text, "none can be chosen")
        _check("set to open models on no computer" in open_as(pack_id, model_id).text, "and then nothing opens")
        choose("auto")

        print("22. Revoking a waiting helper")
        started = time.monotonic()
        browser.post(f"/computers/{id_a}/revoke", data={"csrf_token": _token(browser)})
        created.pop(name_a)
        _check(fake_a.revoked.wait(10), f"A's wait ended with 401 ({time.monotonic() - started:.1f} s)")
        browser.post(f"/computers/{id_b}/revoke", data={"csrf_token": _token(browser)})
        created.pop(name_b)
        _check(fake_b.revoked.wait(10), "and so did B's")
        _check(name_a not in browser.get("/computers").text, "the relay's computers are gone from the page")
    finally:
        try:
            here.post("/logout", data={"csrf_token": _token(here)})
        except Exception:  # noqa: BLE001 - logging out is a courtesy
            pass
        here.close()
    return [("relay key A", key_a), ("relay key B", key_b)]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", default="http://127.0.0.1:9791")
    sub = parser.add_subparsers(dest="command", required=True)

    pair = sub.add_parser("pair", help="pair like a helper would, and save the key")
    pair.add_argument("--name", default="fake helper")
    pair.add_argument("--key-file", required=True)
    pair.set_defaults(run=cmd_pair)

    who = sub.add_parser("whoami", help="ask the server who a saved key belongs to")
    who.add_argument("--key-file", required=True)
    who.set_defaults(run=cmd_whoami)

    relay = sub.add_parser("relay", help="wait for work like a helper, and answer it")
    relay.add_argument("--key-file", required=True)
    relay.add_argument(
        "--slicer", action="append", default=[], help="id:technology:formats, e.g. prusaslicer:fdm:stl,3mf"
    )
    relay.add_argument("--address", help="the address to appear from (X-Forwarded-For)")
    relay.add_argument("--fail", help="answer every open with this failure code")
    relay.set_defaults(run=cmd_relay)

    e2e = sub.add_parser("e2e", help="the scripted end-to-end check (password in OMNICHEST_E2E_PASSWORD)")
    e2e.add_argument("--user", required=True)
    e2e.add_argument("--log-file", help="server log to check for leaked secrets")
    e2e.set_defaults(run=cmd_e2e)

    args = parser.parse_args()
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
