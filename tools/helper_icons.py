"""Draws the helper's nine icons (architecture.md, "The helper"),
and writes them where go-winres embeds them from and where the Linux and
Mac builds take their 64 px pictures.

go-winres builds the .ico itself from one PNG per size, so that is what
this writes: helper/winres/icon-<size>.png, and the same again for each
of the others.

The helper has no artwork of its own and nothing else in this project does either, so its icon is
drawn here rather than copied from anywhere: a chest in the WebUI's accent orange, a cube with a lid
and a clasp; a greyed version of it with a red dot for "something needs you"; the orange cube with a
green dot, in the same corner, while the server runs a task; with a blue dot in the other bottom
corner while a printer has a print under way; with both while both are so; and each of those four
again with a yellow dot at the top right while the tool has a warning. Each dot keeps its own
corner, so any reads the same alone or with the others. Run it and commit what it writes:

    .venv/bin/python tools/helper_icons.py

The pages' icon, omnichest3d/webui/static/icon.png, is a copy of
icon-256.png. tests/unit/test_helper_icons.py re-draws them and compares, so editing
the PNGs by hand fails the suite.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from PIL import Image, ImageDraw

REPO_ROOT = Path(__file__).resolve().parents[1]
DEST = REPO_ROOT / "helper" / "winres"

#: Drawn once at this size and resized down, so the small sizes stay clean.
CANVAS = 256
#: How many times larger the chest is drawn before it becomes the canvas:
#: Pillow draws a slanted line with a ragged edge.
FINER = 4
#: The sizes Windows asks for: the notification area uses 16 and 20 at
#: normal and higher DPI, Settings › Apps uses 32, and the file's own
#: icon in Explorer uses 48 and 256.
SIZES = (16, 20, 24, 32, 48, 64, 128, 256)

# style.css's palette: --accent, a lighter and a darker face of it, and
# --ink for the outline.
ACCENT = (232, 114, 44, 255)
ACCENT_LIGHT = (246, 158, 105, 255)
ACCENT_DARK = (176, 78, 20, 255)
INK = (32, 35, 42, 255)
CLASP = (250, 214, 120, 255)
GREY = (122, 126, 134, 255)
GREY_LIGHT = (168, 172, 180, 255)
GREY_DARK = (86, 90, 98, 255)
GREY_CLASP = (214, 217, 222, 255)
DANGER = (179, 38, 30, 255)
# style.css's --ok.
OK = (46, 125, 50, 255)
# A print under way. style.css has no blue; this one stands apart from the
# orange cube and the green dot at 16 px.
PRINTING = (25, 118, 210, 255)
# The tool has a warning. style.css has no yellow either; this one stands
# apart from the orange cube at 16 px, and from the top bar's orange
# triangle, which says the same in the page.
WARNING = (250, 204, 21, 255)

#: The corners a dot sits in. The red and the green are in the bottom
#: right one, as they always were; the blue has the bottom left to itself,
#: and the yellow the top right.
RIGHT, LEFT, TOP_RIGHT = "right", "left", "top right"

#: Each icon by the stem of its files: whether its cube is greyed, and
#: its dots, each a colour and a corner. winres.json names them APP,
#: ATTENTION, BUSY, PRINTING and BUSY_PRINTING, and the warned ones
#: WARNING, BUSY_WARNING, PRINTING_WARNING and BUSY_PRINTING_WARNING. The
#: attention icon has no warned twin: it outranks every dot.
ICONS = {
    "icon": (False, ()),
    "icon-attention": (True, ((DANGER, RIGHT),)),
    "icon-busy": (False, ((OK, RIGHT),)),
    "icon-printing": (False, ((PRINTING, LEFT),)),
    "icon-busy-printing": (False, ((OK, RIGHT), (PRINTING, LEFT))),
    "icon-warning": (False, ((WARNING, TOP_RIGHT),)),
    "icon-busy-warning": (False, ((OK, RIGHT), (WARNING, TOP_RIGHT))),
    "icon-printing-warning": (False, ((PRINTING, LEFT), (WARNING, TOP_RIGHT))),
    "icon-busy-printing-warning": (False, ((OK, RIGHT), (PRINTING, LEFT), (WARNING, TOP_RIGHT))),
}


def _cube_faces(size: int) -> tuple[list, list, list]:
    """The three faces of an isometric cube, as polygons."""
    middle = size / 2
    width = size * 0.38  # half-width of the cube
    height = size * 0.22  # half-height of a top face
    body = size * 0.30  # how far the sides drop

    top = middle - size * 0.10
    left = (middle - width, top)
    right = (middle + width, top)
    apex = (middle, top - height)
    base = (middle, top + height)

    top_face = [apex, right, base, left]
    left_face = [left, base, (middle, base[1] + body), (left[0], top + body)]
    right_face = [right, base, (middle, base[1] + body), (right[0], top + body)]
    return top_face, left_face, right_face


def _on(face: list, along: float, down: float) -> tuple[float, float]:
    """The point of a side face that lies `along` it, from its outer edge
    to the near corner, and `down` it, each from 0 to 1."""
    outer_top, near_top, near_bottom, outer_bottom = face

    def between(a: tuple, b: tuple, share: float) -> tuple[float, float]:
        return a[0] + (b[0] - a[0]) * share, a[1] + (b[1] - a[1]) * share

    return between(between(outer_top, near_top, along), between(outer_bottom, near_bottom, along), down)


def _chest(greyed: bool) -> Image.Image:
    """The cube with its lid's seam round both sides, and a clasp over the
    seam on the right one."""
    size = CANVAS * FINER
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    canvas = ImageDraw.Draw(image)
    light, mid, dark, metal = (
        (GREY_LIGHT, GREY, GREY_DARK, GREY_CLASP) if greyed else (ACCENT_LIGHT, ACCENT, ACCENT_DARK, CLASP)
    )

    def shape(points: list, fill: tuple[int, int, int, int], width: int) -> None:
        canvas.polygon(points, fill=fill)
        # Past the first corner again, so it is joined as the others are.
        canvas.line([*points, *points[:2]], fill=INK, width=width * FINER, joint="curve")

    top_face, left_face, right_face = _cube_faces(size)
    shape(left_face, dark, 5)
    shape(right_face, mid, 5)
    shape(top_face, light, 5)
    seam = [_on(left_face, 0, 0.36), _on(left_face, 1, 0.36), _on(right_face, 0, 0.36)]
    canvas.line(seam, fill=INK, width=7 * FINER, joint="curve")
    corners = ((0.37, 0.20), (0.63, 0.20), (0.63, 0.60), (0.37, 0.60))
    shape([_on(right_face, along, down) for along, down in corners], metal, 4)
    return image.resize((CANVAS, CANVAS), Image.LANCZOS)


def draw(greyed: bool, dots: tuple[tuple[tuple[int, int, int, int], str], ...]) -> Image.Image:
    """One icon at the working size."""
    image = _chest(greyed)
    canvas = ImageDraw.Draw(image)
    outline_width = max(2, CANVAS // 64)

    for colour, corner in dots:
        # A dot in a corner, the way Windows marks an icon. It stays
        # visible at 16 px, which the cube's detail does not.
        radius = CANVAS * 0.22
        inset = radius + CANVAS * 0.06
        centre = (inset if corner == LEFT else CANVAS - inset, inset if corner == TOP_RIGHT else CANVAS - inset)
        box = [centre[0] - radius, centre[1] - radius, centre[0] + radius, centre[1] + radius]
        canvas.ellipse(box, fill=colour, outline=INK, width=outline_width)
    return image


def sized(stem: str) -> dict[int, Image.Image]:
    """The icon `stem` at every size, as written."""
    image = draw(*ICONS[stem])
    return {size: image.resize((size, size), Image.LANCZOS) for size in SIZES}


def write(dest: Path, stem: str) -> list[Path]:
    written = []
    for size, image in sized(stem).items():
        path = dest / f"{stem}-{size}.png"
        image.save(path, format="PNG", optimize=True)
        written.append(path)
    return written


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dest", default=str(DEST), help="where to write the icons")
    args = parser.parse_args()
    dest = Path(args.dest)
    dest.mkdir(parents=True, exist_ok=True)
    written = [path for stem in ICONS for path in write(dest, stem)]
    print(f"wrote {len(written)} files in {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
