"""The helper's icons are drawn by tools/helper_icons.py, never edited by
hand: its docstring said this test compared them, and there was none."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from PIL import Image, ImageChops

REPO_ROOT = Path(__file__).resolve().parents[2]
WINRES = REPO_ROOT / "helper" / "winres"


def _tool():
    spec = importlib.util.spec_from_file_location("helper_icons", REPO_ROOT / "tools" / "helper_icons.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_icon_is_what_the_tool_draws():
    tool = _tool()
    for stem in tool.ICONS:
        for size, drawn in tool.sized(stem).items():
            with Image.open(WINRES / f"{stem}-{size}.png") as stored:
                assert stored.size == (size, size)
                difference = ImageChops.difference(stored.convert("RGBA"), drawn.convert("RGBA"))
                assert difference.getbbox() is None, f"{stem}-{size}.png - run tools/helper_icons.py"


def test_the_pages_icon_is_the_helpers():
    """The browser's tab and Unraid show it."""
    page = REPO_ROOT / "omnichest3d" / "webui" / "static" / "icon.png"
    assert page.read_bytes() == (WINRES / "icon-256.png").read_bytes(), "copy helper/winres/icon-256.png over it"


def test_winres_embeds_every_icon_the_tool_draws_at_every_size():
    tool = _tool()
    groups = json.loads((WINRES / "winres.json").read_text())["RT_GROUP_ICON"]
    names = {
        "icon": "APP",
        "icon-attention": "ATTENTION",
        "icon-busy": "BUSY",
        "icon-printing": "PRINTING",
        "icon-busy-printing": "BUSY_PRINTING",
        "icon-warning": "WARNING",
        "icon-busy-warning": "BUSY_WARNING",
        "icon-printing-warning": "PRINTING_WARNING",
        "icon-busy-printing-warning": "BUSY_PRINTING_WARNING",
    }
    assert set(names) == set(tool.ICONS)
    for stem, name in names.items():
        assert sorted(groups[name]["0000"]) == sorted(f"{stem}-{size}.png" for size in tool.SIZES)
