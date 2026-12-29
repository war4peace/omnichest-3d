"""The wizards' pictures, which scripts/setup-pictures.py takes: each one
a step names is there, in both themes and the same size in both, and none
is there unnamed."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from PIL import Image

WEBUI = Path(__file__).resolve().parents[2] / "omnichest3d" / "webui"
STEPS = WEBUI / "templates" / "partials" / "new_library"
PICTURES = WEBUI / "static" / "setup"

NAMED = {
    step: re.findall(r'\{\{ picture\("([a-z-]+)", "[^"]+"\) \}\}', (STEPS / f"{step}.html").read_text())
    for step in ("covers", "names", "cleanup", "monitoring")
}


@pytest.mark.parametrize("step", NAMED)
def test_a_step_has_its_pictures_in_both_themes(step):
    assert NAMED[step]
    for name in NAMED[step]:
        light, dark = (Image.open(PICTURES / f"{name}-{theme}.webp") for theme in ("light", "dark"))
        assert light.size == dark.size, name


def test_no_picture_is_left_over():
    named = {f"{name}-{theme}.webp" for names in NAMED.values() for name in names for theme in ("light", "dark")}
    assert {path.name for path in PICTURES.iterdir()} == named


def test_the_pictures_stay_small():
    """They are in every install and every image."""
    assert sum(path.stat().st_size for path in PICTURES.iterdir()) < 1_000_000
