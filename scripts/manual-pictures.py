#!/usr/bin/env python3
"""Takes the pictures of the manual (docs/manual/): the tool's own pages,
over a small made-up library and made-up downloads.

Run it again when a page it takes has changed, look at the pictures, and
commit them:

    .venv/bin/python scripts/manual-pictures.py             # all of them
    .venv/bin/python scripts/manual-pictures.py importing   # one page's

The models, the server and the camera are scripts/setup-pictures.py's,
which says how they are made. Everything in a picture was done by the
tool, from the clicks made here. The printers, the Spoolman and the
helper it talks to are the tests' stand-ins.

Needs Playwright and its Chromium, as the browser tests do, and 7z.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import functools
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Iterator
from pathlib import Path

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[1]
PICTURES = REPO_ROOT / "docs" / "manual" / "pictures"

_spec = importlib.util.spec_from_file_location("setup_pictures", REPO_ROOT / "scripts" / "setup-pictures.py")
assert _spec is not None and _spec.loader is not None
studio = importlib.util.module_from_spec(_spec)
sys.modules["setup_pictures"] = studio
_spec.loader.exec_module(studio)

sys.path.insert(0, str(REPO_ROOT))

GREEN, SAND = (90, 150, 95), (235, 215, 165)


@functools.cache
def _model(number: int) -> bytes:
    """An STL file, a different one for each number and the same one each time."""
    made = {0: studio._moon, 1: studio._gears, 2: studio._boat, 3: studio._puzzle, 4: studio._vase}
    turned = {
        13: [(26, 0), (26, 9), (20, 9), (20, 14), (9, 14), (9, 40), (22, 40), (22, 44), (0.01, 44)],
        14: [(0.01, 0), (24, 0), (26, 4), (26, 62), (23, 62), (23, 4), (0.01, 4)],
        16: [(0.01, 0), (30, 0), (30, 5), (12, 9), (8, 30), (12, 52), (20, 56), (20, 62), (14, 62), (14, 54),
             (0.01, 54)],
    }
    if number in made:
        return studio._stl(made[number]())
    if number in turned:
        return studio._stl(studio._turned(turned[number]))
    return studio._stl(studio._vase(tall=0.4 + number * 0.13, wave=0.01 * number, twist=number * 0.4))


def _picture(shape, paint) -> bytes:
    return studio._photo(shape, paint, studio.WALL, studio.OAK)


def _zip(files: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return out.getvalue()


def _in_volumes(folder: Path, name: str, files: dict[str, bytes]) -> None:
    """A 7z archive split into volumes, as a large download arrives."""
    with tempfile.TemporaryDirectory() as made:
        for file, data in files.items():
            (Path(made) / file).write_bytes(data)
        subprocess.run(
            ["7z", "a", "-bso0", "-mx0", "-v600k", str(folder / name), *(str(Path(made) / file) for file in files)],
            check=True,
        )


def _shoot(tool, name: str, *selectors: str, out: Path, margin: int = 0) -> None:
    """The part of the page that holds `selectors`, in the light theme."""
    page = tool.page
    page.mouse.move(0, 0)
    page.evaluate("document.fonts.ready")
    page.wait_for_timeout(400)
    # A whole-page picture first: taking one can move the page a little.
    page.screenshot(full_page=True)
    boxes = page.evaluate(studio._BOXES, list(selectors))
    left, top = min(b["x"] for b in boxes) - margin, min(b["y"] for b in boxes) - margin
    right, foot = max(b["x"] + b["width"] for b in boxes), max(b["y"] + b["height"] for b in boxes)
    clip = {"x": left, "y": top, "width": right + margin - left, "height": foot + margin - top}
    taken = Image.open(io.BytesIO(page.screenshot(clip=clip, full_page=True))).convert("RGB")
    path = out / f"{name}.webp"
    taken.save(path, "WEBP", quality=88, method=6)
    print(f"{path.name}: {taken.width}x{taken.height}, {path.stat().st_size // 1024} KB")


# --- docs/manual/importing.md ---

LIBRARY = {
    "Lamps/Moon Lamp/moon.stl": 0,
    "Toys/Planetary Gears/gears.stl": 1,
    "Toys/Planetary Gears/ring.stl": 5,
    "Toys/Tug Boat/boat.stl": 2,
}


def _downloads(folder: Path) -> None:
    """One of each thing the page about importing explains."""
    put = {
        "Spiral_Vase-by_Lumen+Forge-v2.zip": _zip({"Spiral Vase/vase.stl": _model(4)}),
        "Spiral_Vase-by_Lumen+Forge-v2.jpg": _picture(studio._vase(), studio.BLUE),
        "puzzle_cube.zip": _zip({"puzzle.stl": _model(3)}),
        "Moss Golem Bust.zip": _zip({"bust.stl": _model(6)}),
        "Moss Golem Supported.zip": _zip({"golem_supported.stl": _model(7)}),
        "Moss Golem.jpg": _picture(studio._vase(tall=1.3), GREEN),
        "Planetary Gears (1).zip": _zip({"gears.stl": _model(1), "ring.stl": _model(5)}),
        "Tug Boat with stand.zip": _zip({"boat.stl": _model(2), "stand.stl": _model(8)}),
        "Desk Dragon.zip": _zip({"dragon.stl": _model(9)})[:30_000],
        "IMG_2043.jpg": _picture(studio._moon(), SAND),
        "invoice.eml": b"Thank you for your order.",
    }
    for name, data in put.items():
        (folder / name).write_bytes(data)
    _in_volumes(folder, "Harbor Lighthouse.7z", {"lighthouse.stl": _model(10), "base.stl": _model(11)})


def _words(tool) -> str:
    return tool.page.locator("main").inner_text()


def _saved(tool) -> None:
    tool.page.wait_for_load_state("networkidle")
    tool.page.wait_for_timeout(400)


def _type(tool, box: str, words: str) -> None:
    at = tool.page.get_by_label(box, exact=True).first
    at.fill(words)
    at.press("Tab")
    _saved(tool)


def _pick(tool, box: str, choice: str) -> None:
    tool.page.get_by_label(box, exact=True).first.select_option(label=choice)
    _saved(tool)


def _prepare(tool) -> None:
    tool.go("/admin/import/prepare")
    tool.page.get_by_role("button", name="Prepare", exact=True).click()
    tool.page.wait_for_timeout(500)
    tool.wait("Prepare", lambda: "Done." in _words(tool))
    _saved(tool)


def _run(tool) -> None:
    tool.go("/admin/import/run")
    tool.page.get_by_role("link", name="Run…").click()
    tool.page.get_by_role("button", name="Continue").click()
    tool.page.wait_for_timeout(500)
    tool.wait("the run", lambda: "Done." in _words(tool))
    _saved(tool)


def _section(tool, heading: str) -> str:
    """The selector of the report's section whose heading starts so."""
    return tool.page.evaluate(
        """heading => {
          const at = [...document.querySelectorAll('.report-section h4, .report-section h5')]
            .find(one => one.textContent.trim().startsWith(heading));
          at.closest('.report-section').id = 'to-shoot-' + heading.replace(/[^a-z]/gi, '');
          return '#' + at.closest('.report-section').id;
        }""",
        heading,
    )


def _importing(browser, out: Path) -> None:
    with studio._tool(browser, {name: _model(number) for name, number in LIBRARY.items()}) as tool:
        tool.page.set_viewport_size({"width": 1720, "height": 1000})
        _downloads(tool.library.parents[1] / "downloads")
        _prepare(tool)
        tool.page.set_viewport_size({"width": 1440, "height": 1000})
        _shoot(tool, "importing-attention", _section(tool, "Attention required"), out=out)
        tool.page.set_viewport_size({"width": 1720, "height": 1000})
        _type(tool, "Pack name for puzzle_cube.zip", "Puzzle Cube")
        _type(tool, "Category for puzzle_cube.zip", "Toys")
        _type(tool, "Add tags to puzzle_cube.zip", "puzzle, gift")
        _type(tool, "Category for Spiral_Vase-by_Lumen+Forge-v2.zip", "Vases")
        for name in ("Moss Golem Bust.zip", "Moss Golem Supported.zip", "Moss Golem.jpg"):
            _type(tool, f"Pack set for {name}", "Moss Golem")
        _shoot(tool, "importing-packs", _section(tool, "Packs ("), out=out)


# --- docs/manual/first-setup.md ---


def _first_setup(browser, out: Path) -> None:
    from omnichest3d import share_address

    # The manual is for the Docker install, whose wizard has a step on
    # monitoring that any other install lacks.
    share_address.in_a_container = lambda: True
    with studio._started(browser, _files()) as tool:
        page = tool.page
        tool.go("/setup")
        page.fill("#setup-name", "Admin")
        page.fill("#setup-password", "made-up-password")
        page.fill("#setup-again", "made-up-password")
        page.get_by_role("button", name="Create account").click()
        page.wait_for_url("**/setup/theme")
        while not page.url.endswith("/setup/library"):
            page.get_by_role("button", name="Next", exact=True).click()
            _saved(tool)
        page.locator('input[name="path"]').first.fill(str(tool.library))
        page.get_by_role("button", name="Check", exact=True).click()
        _saved(tool)
        studio._as_mapped(tool)
        page.locator('input[name="path"]').first.evaluate("box => { box.value = '/libraries/Models'; }")
        _view(tool, "first-setup-library", 900, out=out)


# --- docs/manual/backups.md ---


def _first_restore(browser, out: Path) -> None:
    """The first page of an empty tool that finds the backups of another."""
    from omnichest3d import database_copies
    from omnichest3d.config import Config

    with tempfile.TemporaryDirectory(prefix="omnichest-backups-") as kept, studio._tool(browser, _files()) as old:
        root = old.library.parent.parent
        config = Config(
            stl_dl_path=root / "downloads", stl_tmp_path=root / "scratch", stl_out_path=None,
            config_path=root / "config", log_level="INFO", backup_folder=Path(kept),
            free_space_floor_gb=0.0, free_space_safety_margin=1.15,
        )
        # The days are made up: three nights' backups cannot be waited for.
        for day, with_pictures in (("08", False), ("09", True), ("10", True)):
            made = database_copies.make_copy(config, with_pictures=with_pictures, made_by="daily")
            database_copies._write_meta(made.library_file, "backup_taken_at", f"2027-01-{day}T03:00:00+00:00")
            made.path.rename(made.path.with_name(made.path.name.replace("omnichest3d-", f"omnichest3d-{day}-")))
        with studio._started(browser, _files()) as tool:
            shutil.copytree(kept, tool.library.parent.parent / "config" / "backups")
            tool.go("/restore")
            _view(tool, "first-restore", 720, out=out)


def _after_restore(browser, out: Path) -> None:
    """What a restore left to do: a library and the print folder at another
    path, and a printer without its key."""
    from omnichest3d import after_restore, library_db

    with studio._tool(browser, _files()) as tool:
        libraries = tool.library.parent
        root = libraries.parent
        (root / "gcode").mkdir()
        (root / "gcode" / "moon lamp.gcode").write_text("; a print\n")
        conn = library_db.connect(root / "config")
        try:
            library_db.set_library_folders_aside(conn, [tool.library_id])
            library_db.set_setting(conn, "print_archive_paths", str(root / "prints"), user_id=None)
            with conn:
                conn.execute(
                    "INSERT INTO print_jobs (path, size_bytes, modified_at, read_at) VALUES (?, 1, '2027', '2027')",
                    (str(root / "prints" / "moon lamp.gcode"),),
                )
            printer = library_db.add_printer(conn, "Prusa MK4", "fdm", moonraker_url="http://127.0.0.1:9")
            library_db.set_printer_moonraker_key(conn, printer, "")
            library_db.set_meta(conn, after_restore.NOTE, json.dumps({
                "name": "omnichest3d.db", "taken": "2027-01-10T03:00:00+00:00",
                "libraries": [{"id": tool.library_id, "path": str(tool.library)}],
                "print_folders": [{"path": str(root / "prints"), "now": None}],
                "printers": [printer],
            }))
        finally:
            conn.close()
        tool.library.rename(libraries / "3d-models")
        tool.go("/admin/after-restore")
        # The temporary folder shown as the container it stands for.
        tool.page.evaluate(
            """root => {
              const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
              while (walk.nextNode()) { walk.currentNode.data = walk.currentNode.data.replaceAll(root, ''); }
              for (const box of document.querySelectorAll('.after-restore-path input[type=text]')) {
                box.value = box.value.replaceAll(root, '');
              }
            }""",
            str(root),
        )
        _view(tool, "after-restore", 960, out=out)


# --- the other pages, one library for all of them ---

HOME = {
    **LIBRARY,
    "Toys/Puzzle Cube/cube.stl": 3,
    "Vases/Spiral Vase/vase.stl": 4,
    "Vases/Ribbed Vase/vase.stl": 6,
    "Vases/Garden Set/Small/pot.stl": 7,
    "Vases/Garden Set/Medium/pot.stl": 8,
    "Vases/Garden Set/Large/pot.stl": 9,
    "Office/Headphone Stand/stand.stl": 13,
    "Office/Pen Cup/cup.stl": 14,
    "_UNSORTED/Tug Boat Copy/boat.stl": 2,
    "_UNSORTED/Candle Holder/Candle Holder/holder.stl": 16,
}
#: A second library, for the packs that move.
ARCHIVE = {"Vases/Spiral Vase/tall vase.stl": 5, "Vases/Bud Vase/vase.stl": 10, "Vases/Tall Vase/vase.stl": 12}
TAGS = {
    "Moon Lamp": "lamp, gift", "Planetary Gears": "gift, mechanical", "Tug Boat": "bath, gift",
    "Spiral Vase": "vase mode",
}
SLICERS = [
    {"id": "prusaslicer", "name": "PrusaSlicer", "version": "2.9.6", "technologies": ["fdm"],
     "formats": ["stl", "3mf", "obj", "step"]},
    {"id": "prusa-gcodeviewer", "name": "PrusaSlicer G-code Viewer", "version": "2.9.6", "technologies": ["fdm"],
     "formats": ["gcode", "bgcode"]},
    {"id": "orcaslicer", "name": "OrcaSlicer", "version": "2.4.3", "technologies": ["fdm"],
     "formats": ["stl", "3mf", "obj", "step", "gcode"]},
    {"id": "lychee", "name": "Lychee Slicer", "version": "7.6.6", "technologies": ["resin"],
     "formats": ["stl", "obj"]},
]


def _view(tool, name: str, height: int, *, out: Path, width: int = 1280) -> None:
    """The top of the page, as the browser's window shows it."""
    page = tool.page
    page.set_viewport_size({"width": width, "height": height})
    page.mouse.move(0, 0)
    page.evaluate("document.fonts.ready")
    page.wait_for_timeout(600)
    taken = Image.open(io.BytesIO(page.screenshot())).convert("RGB")
    path = out / f"{name}.webp"
    taken.save(path, "WEBP", quality=88, method=6)
    print(f"{path.name}: {taken.width}x{taken.height}, {path.stat().st_size // 1024} KB")


def _reshaped(project: Path, shapes: list) -> bytes:
    """The project with these shapes in place of the parts of its object,
    which the tests' own projects make of tetrahedrons."""
    meshes = []
    for shape in shapes:
        corners = "".join(f'<vertex x="{x:.3f}" y="{y:.3f}" z="{z:.3f}"/>' for x, y, z in shape.reshape(-1, 3))
        faces = "".join(f'<triangle v1="{n}" v2="{n + 1}" v3="{n + 2}"/>' for n in range(0, 3 * len(shape), 3))
        meshes.append(f"<mesh><vertices>{corners}</vertices><triangles>{faces}</triangles></mesh>")
    made = io.BytesIO()
    with zipfile.ZipFile(project) as before, zipfile.ZipFile(made, "w", zipfile.ZIP_DEFLATED) as after:
        for name in before.namelist():
            text = before.read(name)
            if name == "3D/Objects/object_1.model":
                between = re.split(r"<mesh>.*?</mesh>", text.decode(), flags=re.S)
                text = "".join([between[0], *(m + b for m, b in zip(meshes, between[1:], strict=True))]).encode()
            after.writestr(name, text)
    return made.getvalue()


def _files() -> dict[str, bytes]:
    from tests.unit.test_project_colours import _bambu

    files = {name: _model(number) for name, number in HOME.items()}
    files |= {
        "Lamps/Moon Lamp/photo.jpg": _picture(studio._moon(), SAND),
        "Lamps/Moon Lamp/Assembly guide.pdf": b"%PDF-1.4\n" + bytes(1_340_000),
        "Lamps/Moon Lamp/Wiring diagram.pdf": b"%PDF-1.4\n" + bytes(412_000),
        "Lamps/Moon Lamp/README.txt": b"Print the shell in white, with two walls.\n" * 30,
        "Lamps/Moon Lamp/License.txt": b"Personal use only.\n" * 60,
        "Toys/Tug Boat/photo.jpg": _picture(studio._boat(), studio.RED),
        "Vases/Spiral Vase/photo.jpg": _picture(studio._vase(), studio.BLUE),
        "Office/Pen Cup/Thumbs.db": b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(24_000),
    }
    with tempfile.TemporaryDirectory() as made:
        project = Path(made) / "planter.3mf"
        _bambu(
            project, ["#00B040", "#E01818"], types=["PLA", "PLA"], names=["Generic PLA 1", "Generic PLA 2"],
            objects={1: {"filament": 1, "parts": [{"filament": 1}, {"filament": 2}]}},
        )
        files["Vases/Two-Color Planter/planter.3mf"] = _reshaped(project, [
            studio._turned([(0.01, 0), (24, 0), (34, 60), (30, 60), (21, 5), (0.01, 5)], wave=0.05, waves=12),
            studio._turned([(27, 22), (33.5, 22), (35.5, 36), (29, 36)], wave=0.05, waves=12),
        ])
    return files


def _sliced(shape, objects: list[str], *, printer: str, filament: str, color: str, time_: str, grams: float) -> bytes:
    """What PrusaSlicer leaves in a file, with a picture of the plate."""
    import numpy as np

    from omnichest3d.rendering.mesh_render import render_mesh_thumbnail

    plate = io.BytesIO()
    render_mesh_thumbnail(shape.astype(np.float32), 400).image.save(plate, "PNG")
    data = base64.b64encode(plate.getvalue()).decode()
    return "\n".join([
        "; generated by PrusaSlicer 2.9.6 on 2026-12-20 at 08:36:25 UTC",
        f"; thumbnail begin 400x400 {len(data)}",
        *(f"; {data[at:at + 78]}" for at in range(0, len(data), 78)),
        "; thumbnail end", ";LAYER_CHANGE", ";Z:0.2", "G1 X100 Y100 E1.2",
        *(f"; printing object {name} id:{n} copy 0" for n, name in enumerate(objects)),
        f"; estimated printing time (normal mode) = {time_}", f"; total filament used [g] = {grams}",
        f"; filament used [mm] = {grams * 335:.1f}", "; prusaslicer_config = begin", "; layer_height = 0.2",
        "; nozzle_diameter = 0.4", f"; printer_settings_id = {printer} - 0.4mm", f"; printer_model = {printer}",
        f"; filament_type = {filament}", f"; filament_colour = {color}", "; prusaslicer_config = end", "",
    ]).encode()


def _sliced_in_pack(pack: Path) -> None:
    """Sliced files beside the models, as their maker ships them."""
    studio._put(pack, {
        "sliced/Spiral vase_0.2mm_PETG_3h46m.gcode": b"; G-code\nG1 X100 Y100 E1.2\n" * 90_000,
        "sliced/Spiral vase_0.3mm_PLA_2h10m.gcode": b"; G-code\nG1 X100 Y100 E1.2\n" * 61_000,
        "sliced/Spiral vase_plate_1.gcode.3mf": _zip({"Metadata/plate_1.gcode": os.urandom(900_000)}),
    })


def _prints(folder: Path) -> None:
    put = {
        "Vases/spiral_vase.gcode": _sliced(
            studio._vase(), ["vase.stl"], printer="Atlas 300", filament="PETG", color="#3E7BD6",
            time_="3h 46m 35s", grams=101.5),
        "Toys/planetary_gears.gcode": _sliced(
            studio._gears(), ["gears.stl", "ring.stl"], printer="Atlas 300", filament="PLA", color="#E08A1E",
            time_="5h 12m 4s", grams=88.2),
        "Toys/tug_boat.gcode": _sliced(
            studio._boat(), ["boat.stl"], printer="Pocket 120", filament="PLA", color="#D23B2F",
            time_="1h 24m 10s", grams=22.7),
        "moon_lamp.gcode": _sliced(
            studio._moon(), ["moon.stl"], printer="Atlas 300", filament="PLA", color="#F4F0E0",
            time_="9h 3m 0s", grams=180.4),
    }
    studio._put(folder, put)


@contextlib.contextmanager
def _stand_ins() -> Iterator[tuple]:
    """Two printers and a Spoolman, the tests' own, on this computer."""
    import tests.conftest as fakes
    from tests.unit.test_filaments import _fields, _filament, _spool

    with contextlib.ExitStack() as made:
        def start(fixture):
            wrapped = getattr(fixture, "_get_wrapped_function", None)
            running = contextlib.contextmanager(wrapped() if wrapped else fixture.__wrapped__)()
            return made.enter_context(running)

        printer = start(fakes.fake_moonraker)
        atlas, pocket, spoolman = printer(), printer(), start(fakes.fake_spoolman)()
        atlas.objects |= {
            "print_stats": {"state": "printing", "filename": "Vases/spiral_vase.gcode", "print_duration": 5800.0,
                            "info": {"current_layer": 172, "total_layer": 410}},
            "virtual_sdcard": {"progress": 0.42},
            "extruder": {"temperature": 239.7, "target": 240.0},
            "heater_bed": {"temperature": 80.1, "target": 80.0},
        }
        atlas.files["Vases/spiral_vase.gcode"] = {"estimated_time": 13595, "filament_total": 34000.0}
        colors = [
            ("Basic Green", "Northwind", "PLA", "00A83C", "Opened", 320.0),
            ("Basic Red", "Northwind", "PLA", "DE1A1A", "Opened", 610.0),
            ("Matte White", "Northwind", "PLA", "F4F2EC", "Unopened", 0.0),
            ("Sky Blue", "Lumen", "PETG", "3E7BD6", "Opened", 150.0),
            ("Amber", "Lumen", "PETG", "E08A1E", "Unopened", 0.0),
            ("Flex Black", "Harbor", "TPU", "111111", "Opened", 460.0),
        ]
        spoolman.filaments = [
            _filament(n, name, brand=brand, material=material, colour=color)
            for n, (name, brand, material, color, _state, _used) in enumerate(colors, 1)
        ]
        spoolman.spools = [
            _spool(10 + n, filament, state=state, used=used)
            for n, (filament, (*_name, state, used)) in enumerate(zip(spoolman.filaments, colors, strict=True), 1)
        ]
        spoolman.fields = {entity: list(_fields(entity)) for entity in ("filament", "spool")}
        yield atlas, pocket, spoolman


@contextlib.contextmanager
def _helper(tool) -> Iterator[None]:
    """A helper paired with the admin's account, waiting as the real does."""
    from tests.browser import test_selection_open as helpers

    class At:
        config_path = tool.library.parents[1] / "config"
        stl_out_path = tool.library

    helper = helpers._Helper(
        tool.base, At, computer="OFFICE-PC", account="Admin", slicers=SLICERS,
        # Newer than any helper served, so no page offers an update.
        helper={"version": "99.0", "platform": "windows",
                "kinds": ["open", "identify", "open_folder", "open_models", "show_file", "open_sliced",
                          "open_document"]},
    )
    try:
        yield
    finally:
        helper.stopping.set()


def _pack(tool, name: str) -> str:
    """The address of a pack's page."""
    tool.go(f"/packs?q={name.replace(' ', '+')}")
    return tool.page.locator(".pack-card a[href^='/packs/']", has_text=name).first.get_attribute("href").split("?")[0]


def _organizing(browser, out: Path) -> None:
    """A selection, with a second library that its packs can move to."""
    with studio._tool(browser, _files()) as tool:
        page, archive = tool.page, tool.library.parent / "Archive"
        for name, number in ARCHIVE.items():
            (archive / name).parent.mkdir(parents=True)
            (archive / name).write_bytes(_model(number))
        studio._add(tool, archive)

        tool.go("/packs")
        for name in ("Candle Holder", "Headphone Stand", "Pen Cup"):
            page.get_by_label(f"Select {name}", exact=True).check()
        _view(tool, "organizing-panel", 1000, out=out)
        page.locator("[data-selection-clear]").click()

        # Two packs are named Spiral Vase, one in each library.
        tool.go("/packs?q=library:Models")
        for name in ("Garden Set", "Ribbed Vase", "Spiral Vase"):
            page.get_by_label(f"Select {name}", exact=True).check()
        page.get_by_role("button", name="Move to library…").click()
        page.locator(".modal-panel [name=to]").select_option(label="Archive")
        page.get_by_role("button", name="Move 3 packs").wait_for()
        # The temporary folder's space, smaller than what the tool keeps free.
        page.locator(".pack-move-facts dd").nth(2).evaluate("space => { space.textContent = '2.4 TB'; }")
        _view(tool, "organizing-move", 800, out=out)


def _tour(browser, out: Path) -> None:
    with _stand_ins() as (atlas, pocket, spoolman), studio._tool(browser, _files()) as tool:
        page, root = tool.page, tool.library.parents[1]
        for name, tags in TAGS.items():
            tool.go(_pack(tool, name))
            page.get_by_label("Add tags to this pack").fill(tags)
            page.get_by_role("button", name="Add", exact=True).click()
            _saved(tool)

        tool.go("/packs")
        _view(tool, "finding-packs", 1000, out=out)

        tool.go(f"/admin/libraries?library={tool.library_id}")
        studio._as_mapped(tool)
        _view(tool, "libraries-tab", 800, out=out)
        tool.go(f"/admin/libraries/{tool.library_id}/duplicates/pairs")
        studio._as_mapped(tool)
        _shoot(tool, "cleaning-up-pairs", "#duplicates-pairs-same .duplicates-pair-row", out=out, margin=16)

        _prints(root / "prints")
        tool.go("/admin/settings")
        page.locator("#setting-print-folders input[name=path], input[name=path]").first.fill(str(root / "prints"))
        page.get_by_role("button", name="Add", exact=True).click()
        _saved(tool)
        page.locator("#setting-spoolman-value").fill(spoolman.url)
        page.keyboard.press("Tab")
        _saved(tool)
        tool.go("/prints")
        page.locator("form[action='/admin/print-archive/scan'] button").click()
        tool.wait("the prints", lambda: "moon_lamp.gcode" in _words(tool))
        tool.go("/prints")
        _view(tool, "prints", 820, out=out)
        tool.go("/filaments")
        _view(tool, "filaments", 820, out=out)

        tool.go(_pack(tool, "Two-Color Planter"))
        page.get_by_role("button", name="3D", exact=True).click()
        page.locator(".modal-panel [data-viewer-state=ready]").wait_for()
        page.locator(".modal-panel button[aria-label^='Change this color']").first.click()
        _view(tool, "pack-page-colors", 900, out=out)
        _sliced_in_pack(tool.library / "Vases/Spiral Vase")
        tool.go(_pack(tool, "Spiral Vase"))
        page.get_by_role("button", name="Read again").click()
        tool.wait("the sliced files", lambda: "Sliced files (3)" in _words(tool))
        with _helper(tool):
            tool.go(_pack(tool, "Moon Lamp"))
            _view(tool, "pack-page", 820, out=out)
            page.get_by_role("link", name="Documents (4)").click()
            page.get_by_role("link", name="Assembly guide.pdf").wait_for()
            _view(tool, "pack-page-documents", 880, out=out)
            tool.go(_pack(tool, "Spiral Vase"))
            page.locator("main table").get_by_text("Open…").first.click()
            page.get_by_text("PrusaSlicer").first.wait_for()
            _view(tool, "slicer-open", 880, out=out)
            page.get_by_role("link", name="Sliced files (3)").click()
            page.locator("main table").get_by_text("Open…").first.click()
            page.get_by_text("PrusaSlicer G-code Viewer").wait_for()
            _view(tool, "pack-page-sliced", 880, out=out)

        tool.go("/admin/database")
        page.get_by_role("button", name="Internal").click()
        tool.wait("the backup", lambda: "Made omnichest3d-" in _words(tool))
        tool.go("/admin/database")
        _view(tool, "backups", 800, out=out)

        for name, address in (("Atlas", atlas.url), ("Pocket", pocket.url)):
            tool.go("/printers")
            page.get_by_role("link", name="Add printer…").click()
            page.locator(".modal-panel [name=name]").fill(name)
            page.locator(".modal-panel [name=moonraker_url]").fill(address)
            page.locator(".modal-panel button[type=submit]").first.click()
            _saved(tool)
        time.sleep(3)
        tool.go("/printers")
        _view(tool, "printers", 480, out=out)


TAKES = {
    "importing": _importing, "first-setup": _first_setup, "first-restore": _first_restore,
    "after-restore": _after_restore, "organizing": _organizing, "tour": _tour,
}


def main() -> None:
    parser = argparse.ArgumentParser(description="Take the manual's pictures again.")
    parser.add_argument("which", nargs="*", metavar="page", help=f"only these: {', '.join(TAKES)}")
    parser.add_argument("--out", type=Path, default=PICTURES, help="the folder they are written to")
    asked = parser.parse_args()
    if unknown := set(asked.which) - set(TAKES):
        parser.error(f"no such page: {', '.join(sorted(unknown))}")
    asked.out.mkdir(parents=True, exist_ok=True)

    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        for name in asked.which or TAKES:
            TAKES[name](browser, asked.out)
        browser.close()


if __name__ == "__main__":
    main()
