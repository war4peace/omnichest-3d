#!/usr/bin/env python3
"""Takes the pictures the wizards show: the tool's own pages, over a small
made-up library, in the light and the dark theme.

Run it again when a page it takes has changed, look at the pictures, and
commit them:

    .venv/bin/python scripts/setup-pictures.py

The library is made here, from shapes worked out below, in a temporary
folder that goes when the script ends. The tool that is photographed is
started on a database of its own there, so no library, database or server
of this computer's is read. Everything in a picture was done by the tool:
the thumbnails drawn, the packs renamed, the junk found, the changes
noticed. One thing is not: the temporary folder's path, which the page is
made to show as the /libraries of a Docker install. And what is under the
words about monitoring, which would peep out below them, is hidden.

Needs Playwright and its Chromium, as the browser tests do.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import io
import shutil
import socket
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

PICTURES = REPO_ROOT / "omnichest3d" / "webui" / "static" / "setup"
THEMES = ("light", "dark")
#: Twice the size they are shown at, for a screen that draws finely.
SCALE = 2
#: How long the tool may take over one thing before the script gives up.
PATIENCE_SECONDS = 120


# --- the models ---

Triangles = np.ndarray


def _turned(profile: list[tuple[float, float]], *, sides: int = 96, wave: float = 0.0, waves: int = 8,
            twist: float = 0.0) -> Triangles:
    """A shape turned on a lathe: `profile` is its (radius, height) from
    the bottom up. `wave` flutes it, and `twist` turns the flutes."""
    rings = []
    heights = [height for _, height in profile]
    for radius, height in profile:
        at = np.linspace(0, 2 * np.pi, sides, endpoint=False)
        turn = twist * (height - heights[0]) / max(max(heights) - heights[0], 1e-6)
        r = radius * (1 + wave * np.cos(waves * (at + turn)))
        rings.append(np.stack([r * np.cos(at), r * np.sin(at), np.full(sides, height)], axis=1))
    triangles = []
    for low, high in zip(rings, rings[1:], strict=False):
        low_next, high_next = np.roll(low, -1, axis=0), np.roll(high, -1, axis=0)
        triangles += [np.stack([low, low_next, high_next], axis=1), np.stack([low, high_next, high], axis=1)]
    return np.concatenate(triangles)


def _raised(outline: np.ndarray, low: float, high: float) -> Triangles:
    """A flat outline, given in order around its middle, raised from `low`
    to `high`."""
    after = np.roll(outline, -1, axis=0)
    middle = np.zeros_like(outline) + outline.mean(axis=0)

    def at(points: np.ndarray, height: float) -> np.ndarray:
        return np.column_stack([points, np.full(len(points), height)])

    return np.concatenate([
        np.stack([at(outline, low), at(after, low), at(after, high)], axis=1),
        np.stack([at(outline, low), at(after, high), at(outline, high)], axis=1),
        np.stack([at(middle, high), at(outline, high), at(after, high)], axis=1),
        np.stack([at(middle, low), at(after, low), at(outline, low)], axis=1),
    ])


def _moved(shape: Triangles, x: float = 0, y: float = 0, z: float = 0) -> Triangles:
    return shape + np.array([x, y, z])


def _box(x: float, y: float, z: float) -> Triangles:
    corners = np.array([[-x, -y], [x, -y], [x, y], [-x, y]]) / 2
    return _raised(corners, 0, z)


def _smooth(points: list[tuple[float, float]], steps: int = 60) -> list[tuple[float, float]]:
    """A curve through a profile's points, by height."""
    radius, height = np.array(points).T
    places = np.linspace(0, len(points) - 1, steps)
    whole = np.clip(places.astype(int), 0, len(points) - 2)
    part = places - whole
    part = part * part * (3 - 2 * part)
    return [
        (float(radius[i] + (radius[i + 1] - radius[i]) * p), float(height[i] + (height[i + 1] - height[i]) * q))
        for i, p, q in zip(whole, part, places - whole, strict=True)
    ]


def _vase(*, tall: float = 1.0, wave: float = 0.07, twist: float = 1.2) -> Triangles:
    outside = _smooth([(16, 0), (27, 22 * tall), (24, 45 * tall), (12, 68 * tall), (17, 82 * tall)])
    inside = [(radius - 2, height) for radius, height in reversed(outside) if height > 3]
    return _turned([(0.01, 0), *outside, *inside, (0.01, 3)], wave=wave, twist=twist)


def _gear(teeth: int, radius: float, thick: float = 8) -> Triangles:
    points = []
    for tooth in range(teeth):
        for part, r in ((0.0, radius), (0.22, radius), (0.32, radius * 1.18), (0.62, radius * 1.18), (0.72, radius)):
            at = 2 * np.pi * (tooth + part) / teeth
            points.append((r * np.cos(at), r * np.sin(at)))
    return np.concatenate([
        _raised(np.array(points), 0, thick),
        _turned([(radius * 0.3, thick), (radius * 0.3, thick * 1.8), (0.01, thick * 1.8)]),
    ])


def _gears() -> Triangles:
    return np.concatenate([_gear(16, 24), _moved(_gear(10, 14.5), 42.5, 0), _moved(_gear(8, 11), 8, 39)])


def _boat() -> Triangles:
    side = np.linspace(0, np.pi, 40)
    hull = np.concatenate([
        np.column_stack([34 * np.cos(side), 13 * np.sin(side) ** 0.7]),
        np.column_stack([-34 * np.cos(side), -13 * np.sin(side) ** 0.7])[1:-1],
    ])
    return np.concatenate([
        _raised(hull * 0.86, 0, 5), _raised(hull, 5, 13),
        _moved(_box(24, 15, 13), -4, 0, 13), _moved(_box(28, 18, 2.5), -4, 0, 26),
        _moved(_turned([(4, 0), (4, 13), (5, 13), (5, 16), (0.01, 16)]), -8, 0, 28.5),
        _moved(_turned([(2.2, 0), (2.2, 5), (0.01, 5)]), 24, 0, 13),
    ])


def _puzzle() -> Triangles:
    """A cube of 27 blocks with one turned layer."""
    blocks = []
    for z in range(3):
        turn = np.radians(28 if z == 2 else 0)
        spin = np.array([[np.cos(turn), -np.sin(turn), 0], [np.sin(turn), np.cos(turn), 0], [0, 0, 1]])
        for x in range(3):
            for y in range(3):
                blocks.append(_moved(_box(15.4, 15.4, 15.4), (x - 1) * 16.4, (y - 1) * 16.4, z * 16.4) @ spin.T)
    return np.concatenate(blocks)


def _moon() -> Triangles:
    at = np.linspace(-np.pi / 2 + 0.35, np.pi / 2, 60)
    ball = [(max(26 * np.cos(a), 0.01), 26 * np.sin(a) + 38) for a in at]
    return np.concatenate([
        _turned(ball),
        _turned([(0.01, 0), (20, 0), (20, 4), (10, 9), (9, 14)]),
    ])


def _stl(shape: Triangles) -> bytes:
    from stl import mesh as stl_mesh

    mesh = stl_mesh.Mesh(np.zeros(len(shape), dtype=stl_mesh.Mesh.dtype))
    mesh.vectors[:] = shape
    out = io.BytesIO()
    mesh.save("model.stl", fh=out, mode=2)
    return out.getvalue()


Colour = tuple[int, int, int]


def _photo(shape: Triangles, paint: Colour, wall: Colour, table: Colour) -> bytes:
    """A pack's own picture: the painted model on a table, by a wall."""
    from PIL import Image, ImageChops, ImageDraw, ImageFilter

    from omnichest3d.rendering.mesh_render import render_mesh_thumbnail

    drawn = render_mesh_thumbnail(shape.astype(np.float32), 760).image
    drawn = drawn.crop(drawn.getbbox())
    painted = ImageChops.multiply(drawn.convert("RGB"), Image.new("RGB", drawn.size, paint))
    painted = painted.point(lambda value: min(255, int(value * 1.5)))
    picture = Image.new("RGB", (900, 900), wall)
    ImageDraw.Draw(picture).rectangle((0, 600, 900, 900), fill=table)
    left, foot = (900 - drawn.width) // 2, 810
    shadow = Image.new("L", (900, 900), 0)
    ImageDraw.Draw(shadow).ellipse((left + 30, foot - 110, 900 - left + 40, foot + 25), fill=130)
    picture.paste((20, 20, 24), mask=shadow.filter(ImageFilter.GaussianBlur(24)))
    picture.paste(painted, (left, foot - drawn.height), drawn)
    out = io.BytesIO()
    picture.save(out, "JPEG", quality=92)
    return out.getvalue()


# --- the tool, on a library made for one picture ---


@dataclasses.dataclass
class Tool:
    """The tool, running on its own database, with a browser signed in."""

    base: str
    library: Path
    page: object
    library_id: int = 0

    def go(self, address: str) -> None:
        self.page.goto(f"{self.base}{address}")
        self.page.wait_for_load_state("networkidle")

    def wait(self, what: str, done: Callable[[], object]) -> None:
        deadline = time.monotonic() + PATIENCE_SECONDS
        while not done():
            if time.monotonic() > deadline:
                raise SystemExit(f"gave up after {PATIENCE_SECONDS} seconds waiting for {what}")
            time.sleep(0.2)


def _put(library: Path, files: dict[str, bytes]) -> None:
    for name, data in files.items():
        path = library / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


@contextlib.contextmanager
def _started(browser, files: dict[str, bytes]) -> Iterator[Tool]:
    """The tool as it is first opened, with no account yet, beside a
    folder “Models” that holds `files`."""
    import uvicorn

    from omnichest3d.config import Config
    from omnichest3d.logging_setup import configure_logging
    from omnichest3d.webui.app import create_app

    root = Path(tempfile.mkdtemp(prefix="omnichest-pictures-"))
    try:
        for folder in ("downloads", "scratch", "config"):
            (root / folder).mkdir()
        library = root / "libraries" / "Models"
        _put(library, files)
        config = Config(
            stl_dl_path=root / "downloads", stl_tmp_path=root / "scratch", stl_out_path=None,
            config_path=root / "config", log_level="INFO", log_file=root / "config" / "server.log",
            free_space_floor_gb=0.0, free_space_safety_margin=1.15,
        )
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        configure_logging("INFO", config.log_file)
        app = create_app(config)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        page = browser.new_page(viewport={"width": 1280, "height": 1000}, device_scale_factor=SCALE)
        # The number beside the title would make every picture old at each release.
        page.add_init_script(_NO_VERSION)
        tool = Tool(f"http://127.0.0.1:{port}", library, page)
        try:
            tool.wait("the server", lambda: server.started)
            yield tool
        finally:
            page.close()
            server.should_exit = True
            thread.join(timeout=20)
    finally:
        shutil.rmtree(root, ignore_errors=True)


@contextlib.contextmanager
def _tool(browser, files: dict[str, bytes], **choices: str) -> Iterator[Tool]:
    """The tool, set up, with `files` added as the library “Models” and
    its thumbnails drawn. `choices` are the wizard's fields."""
    with _started(browser, files) as tool:
        _set_up(tool)
        _add(tool, tool.library, **choices)
        yield tool


def _add(tool: Tool, library: Path, **choices: str) -> None:
    """Adds a library, and waits until its thumbnails are drawn."""
    from omnichest3d import library_db

    tool.go(f"/admin/libraries/add?path={library}")
    token = tool.page.locator('input[name="csrf_token"]').first.input_value()
    tool.page.request.post(f"{tool.base}/admin/libraries/add/all", form={
        "csrf_token": token, "path": str(library), "monitored": "on", **choices,
    })
    config = tool.library.parents[1] / "config"

    def ready() -> bool:
        conn = library_db.connect(config)
        try:
            row = conn.execute(
                "SELECT i.folder_id FROM library_imports i JOIN library_folders f ON f.id = i.folder_id "
                "WHERE i.ready_at IS NOT NULL AND f.path = ?", (str(library),)
            ).fetchone()
            left = conn.execute(
                "SELECT COUNT(*) FROM models WHERE id NOT IN (SELECT model_id FROM images.thumbnails)"
            ).fetchone()[0]
            tool.library_id = row["folder_id"] if row else 0
            return bool(row) and not left
        finally:
            conn.close()

    tool.wait("the library and its thumbnails", ready)


def _set_up(tool: Tool) -> None:
    page = tool.page
    tool.go("/setup")
    page.fill("#setup-name", "Admin")
    page.fill("#setup-password", "made-up-password")
    page.fill("#setup-again", "made-up-password")
    page.get_by_role("button", name="Create account").click()
    tool.go("/setup/cancel")
    page.get_by_role("button", name="Cancel configuration").click()
    page.wait_for_load_state("networkidle")


# --- the pictures ---


_NO_VERSION = """addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll(".site-version").forEach(version => version.remove());
})"""
_BOXES = """selectors => selectors.flatMap(selector => [...document.querySelectorAll(selector)].map(one => {
  let at = one.getBoundingClientRect();
  if (one.matches('p, h3')) {
    const words = document.createRange();
    words.selectNodeContents(one);
    const all = [...words.getClientRects()].filter(r => r.width < at.width - 1);
    if (!all.length) { return whole(at); }
    const x = Math.min(...all.map(r => r.left)), y = Math.min(...all.map(r => r.top));
    at = new DOMRect(x, y, Math.max(...all.map(r => r.right)) - x, Math.max(...all.map(r => r.bottom)) - y);
  }
  return whole(at);
  function whole(r) { return {x: r.x + scrollX, y: r.y + scrollY, width: r.width, height: r.height}; }
}))"""


def _shoot(tool: Tool, name: str, *selectors: str, out: Path, hover: str = "", margin: int = 0) -> None:
    """The part of the page that holds `selectors`, in each theme, with the
    pointer over `hover`. Of an element as wide as the page, its words."""
    from PIL import Image

    page = tool.page
    page.mouse.move(0, 0)
    if hover:
        page.locator(hover).hover()
    # The first picture of a page moves it a little, so one is thrown away.
    page.screenshot(full_page=True)
    for theme in THEMES:
        page.evaluate("theme => { document.documentElement.dataset.theme = theme; }", theme)
        page.wait_for_timeout(500)
        boxes = page.evaluate(_BOXES, list(selectors))
        left, top = min(b["x"] for b in boxes) - margin, min(b["y"] for b in boxes) - margin
        right, foot = max(b["x"] + b["width"] for b in boxes), max(b["y"] + b["height"] for b in boxes)
        clip = {"x": left, "y": top, "width": right + margin - left, "height": foot + margin - top}
        taken = Image.open(io.BytesIO(page.screenshot(clip=clip, full_page=True))).convert("RGB")
        if page.evaluate(_BOXES, list(selectors)) != boxes:
            raise SystemExit(f"{name}: the page moved while its picture was taken")
        path = out / f"{name}-{theme}.webp"
        taken.save(path, "WEBP", quality=88, method=6)
        print(f"{path.name}: {taken.width}x{taken.height}, {path.stat().st_size // 1024} KB")


def _as_mapped(tool: Tool) -> None:
    """The temporary folder shown as a Docker install's /libraries."""
    tool.page.evaluate(
        """from => {
          const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
          while (walk.nextNode()) {
            walk.currentNode.data = walk.currentNode.data.replaceAll(from, '/libraries');
          }
        }""",
        str(tool.library.parent),
    )


BLUE, RED = (96, 150, 235), (235, 105, 90)
WALL, OAK = (203, 213, 218), (150, 118, 88)


def _covers(browser, out: Path) -> None:
    # Two packs with a picture of their own, and two without.
    files = {
        "Lamps/Moon Lamp/lamp.stl": _stl(_moon()),
        "Toys/Tug Boat/boat.stl": _stl(_boat()),
        "Toys/Tug Boat/photo.jpg": _photo(_boat(), RED, WALL, OAK),
        "Toys/Puzzle Cube/cube.stl": _stl(_puzzle()),
        "Vases/Dragon Vase/vase.stl": _stl(_vase()),
        "Vases/Dragon Vase/photo.jpg": _photo(_vase(), BLUE, WALL, OAK),
    }
    with _tool(browser, files) as tool:
        tool.go("/packs")
        _shoot(tool, "covers", ".pack-card", out=out, margin=4)


def _names(browser, out: Path) -> None:
    files = {
        "Vases/Dragon_Vase+Tall/vase.stl": _stl(_vase(tall=1.2)),
        "Office/Desk-gears (1)/gears.stl": _stl(_gears()),
        "Toys/TUG BOAT/boat.stl": _stl(_boat()),
        "Toys/Puzzle Cube.zip/cube.stl": _stl(_puzzle()),
    }
    for name, rename in (("names-before", "off"), ("names-after", "on")):
        with _tool(browser, files, rename=rename) as tool:
            tool.go("/packs")
            _shoot(tool, name, ".pack-card", out=out, margin=4)


def _junk(browser, out: Path) -> None:
    files = {
        "Vases/Dragon Vase/vase.stl": _stl(_vase()),
        "Vases/Dragon Vase/Thumbs.db": b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(24_000),
        "Office/Desk Gears/gears.stl": _stl(_gears()),
        "Office/Desk Gears/desktop.ini": b"[.ShellClassInfo]\r\nIconResource=folder.ico,0\r\n",
        "Toys/Tug Boat/boat.stl": _stl(_boat()),
        "Toys/Tug Boat/boat.stl.part": _stl(_boat())[:9_000],
        "Toys/Puzzle Cube/cube.stl": _stl(_puzzle()),
        "Toys/Puzzle Cube/cube.blend1": b"BLENDER-v405" + bytes(180_000),
    }
    with _tool(browser, files) as tool:
        tool.go(f"/admin/libraries/{tool.library_id}/junk")
        _shoot(tool, "junk", *(f".cleanup-{part}" for part in ("action p", "action button", "list h3", "list table")),
               out=out, margin=12)


def _monitoring(browser, out: Path) -> None:
    with _tool(browser, {"Toys/Tug Boat/boat.stl": _stl(_boat())}) as tool:
        icon = f"#library-{tool.library_id}-watching"
        page = tool.page

        def shows(selector: str) -> bool:
            tool.go(f"/admin/libraries?library={tool.library_id}")
            return page.locator(selector).count() > 0

        tool.wait("the monitoring", lambda: shows(f"{icon}.watch-on"))
        _put(tool.library, {
            "Vases/Dragon Vase/vase.stl": _stl(_vase()),
            "Vases/Dragon Vase/photo.jpg": _photo(_vase(), BLUE, WALL, OAK),
            "Toys/Tug Boat/anchor.stl": _stl(_gear(6, 9)),
        })
        tool.wait("the change", lambda: shows(f"{icon} .watch-words time") and "Last change" in page.locator(
            f"{icon} .watch-words").text_content())
        page.get_by_role("button", name="Dismiss").click()
        shows(icon)
        _as_mapped(tool)
        page.add_style_tag(content=".import-panel-facts ~ * { visibility: hidden }")
        line = "p:has(> .import-library-path)"
        _shoot(tool, "monitored", icon, f"{icon} .watch-words", line, out=out, hover=icon, margin=5)
        # Narrow, as the picture is shown, so the lines are read at full size.
        page.set_viewport_size({"width": 860, "height": 900})
        tool.go("/admin/logs?q=in+%E2%80%9CModels%E2%80%9D%2C")
        _shoot(tool, "monitoring-log", ".log-day", ".log-row", out=out, margin=12)


TAKES = {"covers": _covers, "names": _names, "junk": _junk, "monitoring": _monitoring}


def main() -> None:
    parser = argparse.ArgumentParser(description="Take the wizards' pictures again.")
    parser.add_argument("which", nargs="*", metavar="picture", help=f"only these: {', '.join(TAKES)}")
    parser.add_argument("--out", type=Path, default=PICTURES, help="the folder they are written to")
    asked = parser.parse_args()
    if unknown := set(asked.which) - set(TAKES):
        parser.error(f"no such picture: {', '.join(sorted(unknown))}")
    asked.out.mkdir(parents=True, exist_ok=True)

    from playwright.sync_api import sync_playwright

    from omnichest3d.execution import library_watch
    from omnichest3d.webui import library_looks, library_watching

    # As in a Docker install, where a library is monitored; and with the
    # minutes that monitoring waits made seconds.
    library_looks.looks_here = lambda: True
    library_watch.Watcher.__init__.__kwdefaults__["quiet"] = 2.0
    library_watching.LibraryWatching.__init__.__kwdefaults__["tries_every"] = 2.0
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        for name in asked.which or TAKES:
            TAKES[name](browser, asked.out)
        browser.close()


if __name__ == "__main__":
    main()
