"""Nothing in the suite can reach an installation's own app data.

A test that builds its config with `Config.from_env()` gets this machine's
real settings, and whatever it calls then opens the library database that
config points at, `~/.local/share/omnichest3d/omnichest3d.db` by default.
Three separate things would happen to that database:

- **any pending migration is applied.** Some of them rebuild a table under
  live data, with foreign_keys OFF around a DROP TABLE. Run the suite on a
  checkout whose schema is ahead of the installed database and that rebuild
  happens to the only copy.
- **rows are written.** planning/library_match.py upserts into
  `source_hash_cache` for every unit it hashes.
- **the journal mode is converted.** library_db.connect issues
  `PRAGMA journal_mode = WAL`, which is a real change to a database still
  in rollback mode.

Setting the env var rather than patching `Config.from_env` is deliberate:
`from_env` is the only reader of `OMNICHEST_CONFIG_PATH` (config.py), so this
covers every current and future caller, including one in a subprocess.
"""

import pytest


@pytest.fixture(scope="session", autouse=True)
def isolated_appdata(tmp_path_factory):
    """`pytest.MonkeyPatch()` directly, not the `monkeypatch` fixture -
    that one is function-scoped and cannot be requested from a
    session-scoped fixture. This is the pattern pytest documents for
    exactly that case."""
    appdata = tmp_path_factory.mktemp("appdata")
    mp = pytest.MonkeyPatch()
    mp.setenv("OMNICHEST_CONFIG_PATH", str(appdata))
    # The two folders without a default.
    mp.setenv("OMNICHEST_STL_DL_PATH", str(appdata / "no-downloads"))
    mp.setenv("OMNICHEST_STL_TMP_PATH", str(appdata / "no-scratch"))
    yield appdata
    mp.undo()


@pytest.fixture(scope="session", autouse=True)
def cheap_bcrypt():
    """bcrypt at its minimum cost for the whole session, and the shipped
    cost handed to the one test that pins it.

    12 rounds is ~186 ms a hash or check, and the suite does hundreds of
    them: the account tests took 4-5 s each, and under a parallel run the
    login timing tests - "a successful login is not delayed" against a 0.3
    s floor - went past their thresholds. 4 rounds is under a millisecond.
    Production is untouched: omnichest3d/webui/auth.py reads BCRYPT_ROUNDS
    when it hashes, and checking reads the cost out of the stored hash."""
    from omnichest3d.webui import auth

    shipped = auth.BCRYPT_ROUNDS
    mp = pytest.MonkeyPatch()
    mp.setattr(auth, "BCRYPT_ROUNDS", 4)
    yield shipped
    mp.undo()


#: The full-size preview renders at this in the suite, instead of the
#: shipped 1024. Anything above THUMBNAIL_SIZE_PX (256) keeps every test
#: honest - several check that the hover size is a BIGGER render than the
#: row's - and 320 costs ~10x fewer pixels than 1024.
TEST_PREVIEW_SIZE_PX = 320


@pytest.fixture(scope="session", autouse=True)
def smaller_previews():
    """Full-size previews at 320 px for the whole session, and the shipped
    size handed to the test that pins it.

    Measured: rendering at 1024 px in software (OSMesa, 2x supersampled, 8x
    multisampled) is 683 ms for a CUBE, against ~90 ms at 320, and it was
    about 60% of the suite's CPU - a whole parallel run went from 65 s to
    36 s at a smaller size.

    Patched in every module that binds the name, because each `from ...
    import PREVIEW_SIZE_PX` is its own binding. Spawned render workers
    re-import those modules and would read 1024 regardless, which is why
    execution/thumbnailing.py now takes the size as an argument from the
    process that queued the work; test_thumbnailing.py checks both that
    every binding is covered and that the size reaches a spawned worker."""
    from omnichest3d import constants
    from omnichest3d.execution import thumbnailing
    from omnichest3d.webui import routes_admin_packs, routes_admin_precheck

    assert TEST_PREVIEW_SIZE_PX > constants.THUMBNAIL_SIZE_PX
    shipped = constants.PREVIEW_SIZE_PX
    mp = pytest.MonkeyPatch()
    for module in (constants, thumbnailing, routes_admin_packs, routes_admin_precheck):
        mp.setattr(module, "PREVIEW_SIZE_PX", TEST_PREVIEW_SIZE_PX)
    yield shipped
    mp.undo()


@pytest.fixture(scope="session", autouse=True)
def no_login_floor():
    """No failed-login floor for the whole session, and the shipped floor
    handed to the test that pins it.

    Every refused login, password change and pairing code waits out the
    floor, 3 s shipped, and a dozen tests did so only on their way to
    asserting something else. The tests that are ABOUT the floor set
    their own, shorter one, as they always have. Patched in every module
    that binds the name, for the reason smaller_previews gives."""
    from omnichest3d.webui import auth, routes_account, routes_auth, routes_computers

    shipped = auth.FAILED_LOGIN_FLOOR_SECONDS
    mp = pytest.MonkeyPatch()
    for module in (auth, routes_account, routes_auth, routes_computers):
        mp.setattr(module, "FAILED_LOGIN_FLOOR_SECONDS", 0.0)
    yield shipped
    mp.undo()


@pytest.fixture(scope="session", autouse=True)
def no_look_after_a_start():
    """No look through the libraries when a test's server starts, as
    outside a container: the suite runs in the Docker image too, where
    every one of them would start a job its test knows nothing of. The
    tests of the look ask for it themselves (test_library_looks.py)."""
    from omnichest3d.webui import library_looks

    mp = pytest.MonkeyPatch()
    mp.setattr(library_looks, "looks_here", lambda: False)
    yield
    mp.undo()


#: The pre-check's growth probe in the suite, instead of the shipped 3 s.
#: Positive, so the probe still runs - two fingerprints and a wait - in
#: every test that has an unfinished download in it.
TEST_DOWNLOAD_PROBE_SECONDS = 0.05


@pytest.fixture(scope="session", autouse=True)
def short_download_probe():
    """A 50 ms growth probe for the whole session, and the shipped length
    handed to the test that pins it.

    Only Configs built without naming the probe get it: the tests that
    watch a file grow replace the sleep itself, and the integration tests
    set their own. Before this, every unit test with a half-written
    archive in it waited three seconds for a probe it was not about -
    eleven of them."""
    from omnichest3d import config

    shipped = config.DEFAULT_DOWNLOAD_PROBE_SECONDS
    mp = pytest.MonkeyPatch()
    mp.setattr(config, "DEFAULT_DOWNLOAD_PROBE_SECONDS", TEST_DOWNLOAD_PROBE_SECONDS)
    yield shipped
    mp.undo()


@pytest.fixture
def make_rar_volume():
    """Writes a file whose RAR5 header really does declare it a volume.

    Not a fake with a `.rar` name: discovery/scanner.py's recovery pass
    exists precisely to stop believing names, so a fixture it could
    believe would test nothing. Only the main archive header and the
    first file block are built - that is all
    discovery/rar_volume_header.py reads, and the parse of those exact
    bytes is covered field by field in
    tests/unit/test_rar_volume_header.py.
    """

    def _vint(n: int) -> bytes:
        out = bytearray()
        while True:
            byte = n & 0x7F
            n >>= 7
            if not n:
                return bytes(out + bytes([byte]))
            out.append(byte | 0x80)

    def _block(header_type: int, flags: int, rest: bytes = b"") -> bytes:
        body = _vint(header_type) + _vint(flags) + rest
        return b"\xde\xad\xbe\xef" + _vint(len(body)) + body

    def _make(path, volume_number: int | None = None, size: int = 64):
        """`volume_number` is 1-based; None writes an ordinary
        non-volume archive. Volume 1 gets no number field and no
        continuation flag, exactly as a real first volume does."""
        if volume_number is None:
            payload = _block(1, 0, _vint(0)) + _block(2, 0)
        elif volume_number == 1:
            payload = _block(1, 0, _vint(0x01)) + _block(2, 0)
        else:
            payload = _block(1, 0, _vint(0x03) + _vint(volume_number - 1)) + _block(2, 0x08)
        payload = b"Rar!\x1a\x07\x01\x00" + payload
        path.write_bytes(payload + b"\x00" * max(0, size - len(payload)))
        return path

    return _make


@pytest.fixture
def cube_stl():
    """Writes a real 12-triangle unit cube with numpy-stl, binary or ASCII -
    not bytes that merely start the way an STL does.

    The 3D viewer's mesh route (webui/mesh_export.py) tells binary from
    ASCII by size alone, then serves one and converts the other, so a
    fixture numpy-stl could not read back would exercise neither path.
    """
    import numpy as np
    from stl import mesh as stl_mesh
    from stl.stl import Mode

    corners = np.array(
        [[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 0], [0, 0, 1], [1, 0, 1], [1, 1, 1], [0, 1, 1]],
        dtype=np.float32,
    )
    faces = np.array(
        [[0, 3, 1], [1, 3, 2], [0, 4, 7], [0, 7, 3], [4, 5, 6], [4, 6, 7],
         [5, 1, 2], [5, 2, 6], [2, 3, 6], [3, 7, 6], [0, 1, 5], [0, 5, 4]]
    )

    def _make(path, ascii: bool = False, scale: float = 1.0):
        path.parent.mkdir(parents=True, exist_ok=True)
        cube = stl_mesh.Mesh(np.zeros(len(faces), dtype=stl_mesh.Mesh.dtype))
        cube.vectors[:] = corners[faces] * scale
        cube.save(str(path), mode=Mode.ASCII if ascii else Mode.BINARY)
        return path

    return _make


@pytest.fixture
def cube_3mf():
    """Writes a 12-triangle unit cube as a real 3MF package, for the 3D
    viewer's non-STL conversion path (webui/mesh_export.py). The 3MF is
    the format the mesh route converts most - it is 803 of one library's
    files - so the fixture is a real zip the loader resolves, not bytes
    shaped like one."""
    import zipfile

    content_types = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
        "</Types>"
    ).encode()
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Target="/3D/3dmodel.model" Id="rel-1" '
        'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>'
        "</Relationships>"
    ).encode()
    ns = 'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"'
    verts = [(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0), (0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1)]
    tris = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
            (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)]

    def _make(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        v = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in verts)
        t = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in tris)
        doc = (
            f'<?xml version="1.0" encoding="UTF-8"?><model {ns} unit="millimeter"><resources>'
            f'<object id="1" type="model"><mesh><vertices>{v}</vertices>'
            f"<triangles>{t}</triangles></mesh></object></resources>"
            '<build><item objectid="1"/></build></model>'
        ).encode()
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("[Content_Types].xml", content_types)
            z.writestr("_rels/.rels", rels)
            z.writestr("3D/3dmodel.model", doc)
        return path

    return _make


@pytest.fixture
def make_video():
    """Writes a real, decodable H.264 mp4 - not a fake with an .mp4 name.

    The renderer's whole job is to reach past a dead opening, so a
    fixture that cannot be decoded would test nothing at all. `black_for`
    frames of nothing, then a bright square: the first shape a vendor
    turntable's fade-in has, and the shape that caught a real bug - a
    seek lands on a KEYFRAME, so aiming a third of the way in rewound to
    frame 0 and every scored frame was black.
    """
    import av
    import numpy as np

    def _make(path, frames: int = 60, size: int = 64, black_for: int = 30):
        path.parent.mkdir(parents=True, exist_ok=True)
        with av.open(str(path), mode="w") as container:
            stream = container.add_stream("libx264", rate=30)
            stream.width = stream.height = size
            stream.pix_fmt = "yuv420p"
            for index in range(frames):
                pixels = np.zeros((size, size, 3), dtype=np.uint8)
                if index >= black_for:
                    pixels[size // 4 : 3 * size // 4, size // 4 : 3 * size // 4] = 255
                container.mux(stream.encode(av.VideoFrame.from_ndarray(pixels, format="rgb24")))
            container.mux(stream.encode())
        return path

    return _make


@pytest.fixture
def fake_moonraker():
    """A real HTTP server that answers like a printer's Moonraker.

    Real, not a patched urllib: the thing omnichest3d/moonraker.py most
    needs to be right about is what goes over the socket - which path,
    which method, which header - and a mock would only confirm what the
    test already assumed. Stdlib `http.server`, on 127.0.0.1 and a port
    the OS picks, so parallel tests never collide.

    Calling the fixture starts one printer and returns it; call it twice
    for two. Each records every request it receives, whatever the method,
    so a test can assert that nothing but an allow-listed GET ever
    arrived - the property that matters on an API where a plain GET to
    /printer/emergency_stop shuts the machine down.
    """
    import json
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlsplit

    class FakeMoonraker:
        def __init__(self):
            self.jobs: list[dict] = []
            self.components = ["history", "file_manager", "machine"]
            #: What /server/info says about Klipper - `ready`, `shutdown`, ...
            self.klippy_state = "ready"
            self.klippy_connected = True
            #: Klipper's objects, as /printer/objects/query answers them.
            #: Idle by default; a test sets `printing` and a file.
            self.objects: dict = {
                "print_stats": {"state": "standby", "filename": "", "print_duration": 0.0, "info": {}},
                "virtual_sdcard": {"progress": 0.0},
                "extruder": {"temperature": 26.4, "target": 0.0},
                "heater_bed": {"temperature": 26.0, "target": 0.0},
                "display_status": {"message": None},
            }
            #: A file's parsed slicer header, by its path under gcodes, as
            #: /server/files/metadata answers it; any other file is a 404.
            self.files: dict[str, dict] = {}
            #: (method, path, query, headers) for every request, in order.
            self.requests: list[tuple[str, str, dict, dict]] = []
            #: path -> (status, body) served instead of the real answer.
            self.override: dict[str, tuple[int, bytes]] = {}
            #: path -> extra response headers, such as a redirect's Location.
            self.override_headers: dict[str, dict[str, str]] = {}
            #: Seconds between the body's bytes, sent one at a time.
            self.trickle = 0.0
            #: Most jobs one history page returns, whatever `limit` said -
            #: a Moonraker that caps `limit=0` is what paging is for.
            self.page_cap: int | None = None
            #: Seconds to sit on a request before answering.
            self.delay = 0.0
            fake = self

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def _handle(self):
                    parts = urlsplit(self.path)
                    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
                    fake.requests.append((self.command, parts.path, query, dict(self.headers)))
                    if fake.delay:
                        time.sleep(fake.delay)
                    if parts.path in fake.override:
                        status, body = fake.override[parts.path]
                    elif self.command != "GET":
                        status, body = 405, b'{"error": "method not allowed"}'
                    elif parts.path == "/server/info":
                        info = {
                            "components": fake.components,
                            "klippy_state": fake.klippy_state,
                            "klippy_connected": fake.klippy_connected,
                        }
                        status, body = 200, json.dumps({"result": info}).encode()
                    elif parts.path == "/printer/objects/query":
                        status, body = 200, json.dumps({"result": {"status": fake.objects}}).encode()
                    elif parts.path == "/server/history/list":
                        status, body = 200, json.dumps({"result": fake._history(query)}).encode()
                    elif parts.path == "/server/files/metadata" and query.get("filename") in fake.files:
                        meta = {"filename": query["filename"], **fake.files[query["filename"]]}
                        status, body = 200, json.dumps({"result": meta}).encode()
                    else:
                        status, body = 404, b'{"error": "not found"}'
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    for name, value in fake.override_headers.get(parts.path, {}).items():
                        self.send_header(name, value)
                    self.end_headers()
                    if not fake.trickle:
                        self.wfile.write(body)
                        return
                    try:
                        for byte in body:
                            self.wfile.write(bytes([byte]))
                            self.wfile.flush()
                            time.sleep(fake.trickle)
                    except OSError:
                        pass  # the client gave up, which is what the test wanted

                do_GET = do_POST = do_PUT = do_DELETE = _handle

            self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            # shutdown() waits for the serve loop's next poll, which is
            # 0.5 s by default - paid on every test that starts a printer.
            self._thread = threading.Thread(
                target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
            )
            self._thread.start()
            self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

        def _history(self, query: dict) -> dict:
            # `or 0`: a test serves a job with no start on purpose, to see the
            # importer skip it - the fake must not be the thing that fails.
            ordered = sorted(self.jobs, key=lambda job: job.get("start_time") or 0)
            if query.get("order", "desc") == "desc":
                ordered.reverse()
            start = int(query.get("start", 0))
            limit = int(query.get("limit", 50))
            page = ordered[start : start + limit] if limit else ordered[start:]
            if self.page_cap is not None:
                page = page[: self.page_cap]
            return {"count": len(self.jobs), "jobs": page}

        @property
        def paths_requested(self) -> list[tuple[str, str]]:
            return [(method, path) for method, path, _, _ in self.requests]

        def stop(self):
            self._server.shutdown()
            self._server.server_close()

    started: list[FakeMoonraker] = []

    def _start() -> FakeMoonraker:
        started.append(FakeMoonraker())
        return started[-1]

    yield _start
    for fake in started:
        fake.stop()


@pytest.fixture
def fake_spoolman():
    """A real HTTP server that answers as Spoolman 0.27.1 does, for
    omnichest3d/spoolman.py and the pages that read it.

    Real for the reason fake_moonraker is: what matters is what crosses
    the socket, and above all that nothing but the setup's fields is ever
    written. Its answers are 0.27.1's as measured (field definitions,
    X-Total-Count, archived spools left out unless asked for).

    Calling the fixture starts one Spoolman and returns it. It records
    every request, whatever the method, with its JSON body.
    """
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlsplit

    class FakeSpoolman:
        def __init__(self):
            self.version = "0.27.1"
            self.filaments: list[dict] = []
            #: A spool with "archived": True is left out unless asked for.
            self.spools: list[dict] = []
            #: entity -> its field definitions, as Spoolman lists them.
            self.fields: dict[str, list[dict]] = {"filament": [], "spool": []}
            #: Whether a list says how many it holds in X-Total-Count.
            self.counts = True
            #: Keys whose POST Spoolman refuses, with 422.
            self.refused: set[str] = set()
            #: (method, path, query, body) for every request, in order.
            self.requests: list[tuple[str, str, dict, object]] = []
            #: path -> (status, body) served instead of the real answer.
            self.override: dict[str, tuple[int, bytes]] = {}
            #: path -> extra response headers, such as a redirect's Location.
            self.override_headers: dict[str, dict[str, str]] = {}
            fake = self

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def _handle(self):
                    parts = urlsplit(self.path)
                    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
                    length = int(self.headers.get("Content-Length") or 0)
                    raw = self.rfile.read(length) if length else b""
                    body = json.loads(raw) if raw else None
                    fake.requests.append((self.command, parts.path, query, body))
                    status, answer, headers = fake._answer(self.command, parts.path, query, body)
                    payload = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    for name, value in {**headers, **fake.override_headers.get(parts.path, {})}.items():
                        self.send_header(name, value)
                    self.end_headers()
                    self.wfile.write(payload)

                do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _handle

            self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            self._thread = threading.Thread(
                target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
            )
            self._thread.start()
            self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

        def _listed(self, records: list[dict], query: dict) -> tuple[int, object, dict]:
            limit = int(query["limit"]) if "limit" in query else None
            page = records[:limit] if limit is not None else records
            headers = {"X-Total-Count": str(len(records))} if self.counts else {}
            return 200, page, headers

        def _answer(self, method: str, path: str, query: dict, body) -> tuple[int, object, dict]:
            if path in self.override:
                status, answer = self.override[path]
                return status, answer, {}
            api = "/api/v1/"
            name = path[len(api):] if path.startswith(api) else None
            if method == "GET" and name == "info":
                return 200, {"version": self.version, "db_type": "sqlite"}, {}
            if method == "GET" and name == "health":
                return 200, {"status": "healthy"}, {}
            if method == "GET" and name == "filament":
                return self._listed(self.filaments, query)
            if method == "GET" and name == "spool":
                archived = query.get("allow_archived") == "true"
                return self._listed([s for s in self.spools if archived or not s.get("archived")], query)
            if method == "GET" and name == "setting/currency":
                return 200, {"value": '"EUR"', "is_set": False, "type": "string"}, {}
            if name and name.startswith("field/"):
                entity, _, key = name[len("field/"):].partition("/")
                if entity not in self.fields:
                    return 404, {"detail": "Not Found"}, {}
                if method == "GET" and not key:
                    return 200, self.fields[entity], {}
                if method == "POST" and key:
                    if key in self.refused:
                        return 422, {"message": "refused"}, {}
                    kept = [f for f in self.fields[entity] if f["key"] != key]
                    self.fields[entity] = [*kept, {**body, "key": key, "entity_type": entity}]
                    return 200, self.fields[entity], {}
            return 404, {"detail": "Not Found"}, {}

        @property
        def writes(self) -> list[tuple[str, str, object]]:
            """Every request but a GET: (method, path, body)."""
            return [(method, path, body) for method, path, _, body in self.requests if method != "GET"]

        def stop(self):
            self._server.shutdown()
            self._server.server_close()

    started: list[FakeSpoolman] = []

    def _start() -> FakeSpoolman:
        started.append(FakeSpoolman())
        return started[-1]

    yield _start
    for fake in started:
        fake.stop()


@pytest.fixture
def trickled_headers():
    """A server on 127.0.0.1 that sends its answer's headers a line at a
    time, each line well inside a socket timeout, and the rest of the
    answer after the last: what a request's deadline must cut short
    (omnichest3d/http_deadline.py).

    Calling the fixture starts one, sending `lines` header lines `gap`
    seconds apart and then `body` as JSON, and returns its address. A
    client that waits for all of it gets a 200 and the body, so a test
    tells a deadline that held from one that did not by what it gets,
    never by how long it took.
    """
    import socket
    import threading
    import time

    listeners: list[socket.socket] = []
    threads: list[threading.Thread] = []

    def _serve(conn: socket.socket, lines: int, gap: float, body: bytes) -> None:
        with conn:
            try:
                conn.settimeout(10)
                request = b""
                while b"\r\n\r\n" not in request:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    request += chunk
                conn.sendall(b"HTTP/1.1 200 OK\r\n")
                for n in range(lines):
                    time.sleep(gap)
                    conn.sendall(f"X-Line-{n}: {n}\r\n".encode())
                conn.sendall(
                    b"Content-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s"
                    % (len(body), body)
                )
            except OSError:
                pass  # the client gave up, which is what the test wanted

    def _accept(listener: socket.socket, lines: int, gap: float, body: bytes) -> None:
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            thread = threading.Thread(target=_serve, args=(conn, lines, gap, body), daemon=True)
            thread.start()
            threads.append(thread)

    def _start(*, lines: int = 40, gap: float = 0.05, body: bytes = b"{}") -> str:
        listener = socket.create_server(("127.0.0.1", 0))
        listeners.append(listener)
        threading.Thread(target=_accept, args=(listener, lines, gap, body), daemon=True).start()
        return f"http://127.0.0.1:{listener.getsockname()[1]}"

    yield _start
    for listener in listeners:
        try:
            listener.shutdown(socket.SHUT_RDWR)  # wakes the accept
        except OSError:
            pass
        listener.close()
    for thread in threads:
        thread.join(timeout=5)


@pytest.fixture(scope="session", autouse=True)
def roomy_data_disk():
    """No 2 GB minimum where the databases live for the whole session, and
    the shipped minimum handed to the test that pins it.

    Every job a test starts asks first whether its appdata's disk has
    room: the two databases' size, and never under 2 GB. A test's
    appdata is in /tmp, whose free space is whatever the machine and the
    rest of the suite leave, so with the minimum in place a test would
    pass or fail with it. Its databases are a few MB, so the floor still
    stands; the tests that are about it give `disk_usage` their own
    numbers."""
    from omnichest3d import appdata

    shipped = appdata.DATA_FLOOR_MIN_BYTES
    mp = pytest.MonkeyPatch()
    mp.setattr(appdata, "DATA_FLOOR_MIN_BYTES", 0)
    yield shipped
    mp.undo()
