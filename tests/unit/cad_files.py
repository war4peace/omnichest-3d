"""Small STEP and IGES files, made up for the tests.

A STEP file here is one or more boxes, each a solid of six flat faces, with
a color of its own or none. An IGES file is one or more flat panels, each a
ruled surface between two lines. Both are written from their formats'
definitions, so no test needs a CAD program or somebody's file.
"""

from __future__ import annotations

from collections.abc import Sequence
from itertools import pairwise
from typing import NamedTuple


class Box(NamedTuple):
    #: Its size along X, Y and Z, in the file's unit.
    size: tuple[float, float, float]
    #: Where its lowest corner is.
    at: tuple[float, float, float] = (0.0, 0.0, 0.0)
    #: 0 to 1 each, or None for no color.
    colour: tuple[float, float, float] | None = None
    #: How much light passes through it, 0 to 1.
    transparency: float = 0.0


_STEP_UNITS = {"mm": "SI_UNIT(.MILLI.,.METRE.)", "m": "SI_UNIT($,.METRE.)"}

#: A box's faces by its corners, each counted against the clock from outside.
#: A corner's number has a bit for each axis.
_FACES = ((0, 2, 3, 1), (4, 5, 7, 6), (0, 1, 5, 4), (2, 6, 7, 3), (0, 4, 6, 2), (1, 3, 7, 5))


class _Step:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def add(self, text: str) -> str:
        self.lines.append(f"#{len(self.lines) + 1}={text};")
        return f"#{len(self.lines)}"

    def point(self, xyz: Sequence[float]) -> str:
        return self.add(f"CARTESIAN_POINT('',({','.join(repr(float(n)) for n in xyz)}))")

    def direction(self, xyz: Sequence[float]) -> str:
        return self.add(f"DIRECTION('',({','.join(repr(float(n)) for n in xyz)}))")


def _minus(one: Sequence[float], other: Sequence[float]) -> list[float]:
    return [a - b for a, b in zip(one, other, strict=True)]


def _unit(xyz: Sequence[float]) -> list[float]:
    length = sum(n * n for n in xyz) ** 0.5
    return [n / length for n in xyz]


def _cross(a: Sequence[float], b: Sequence[float]) -> list[float]:
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def _solid(step: _Step, box: Box) -> str:
    corners = [[box.at[axis] + box.size[axis] * (n >> axis & 1) for axis in range(3)] for n in range(8)]
    vertices = [step.add(f"VERTEX_POINT('',{step.point(corner)})") for corner in corners]
    edges: dict[tuple[int, int], str] = {}
    faces = []
    for face in _FACES:
        turned = []
        for start, end in pairwise((*face, face[0])):
            if (end, start) in edges:
                turned.append(step.add(f"ORIENTED_EDGE('',*,*,{edges[end, start]},.F.)"))
                continue
            along = step.direction(_unit(_minus(corners[end], corners[start])))
            vector = step.add(f"VECTOR('',{along},1.0)")
            line = step.add(f"LINE('',{step.point(corners[start])},{vector})")
            edges[start, end] = step.add(f"EDGE_CURVE('',{vertices[start]},{vertices[end]},{line},.T.)")
            turned.append(step.add(f"ORIENTED_EDGE('',*,*,{edges[start, end]},.T.)"))
        loop = step.add(f"EDGE_LOOP('',({','.join(turned)}))")
        bound = step.add(f"FACE_OUTER_BOUND('',{loop},.T.)")
        first = _unit(_minus(corners[face[1]], corners[face[0]]))
        outward = _unit(_cross(first, _minus(corners[face[2]], corners[face[1]])))
        place = f"{step.point(corners[face[0]])},{step.direction(outward)},{step.direction(first)}"
        plane = step.add(f"PLANE('',{step.add(f"AXIS2_PLACEMENT_3D('',{place})")})")
        faces.append(step.add(f"ADVANCED_FACE('',({bound}),{plane},.T.)"))
    shell = step.add(f"CLOSED_SHELL('',({','.join(faces)}))")
    return step.add(f"MANIFOLD_SOLID_BREP('',{shell})")


def step_file(*boxes: Box, unit: str = "mm") -> bytes:
    """A STEP file of these boxes, sized in `unit`."""
    step = _Step()
    context = step.add("APPLICATION_CONTEXT('automotive design')")
    step.add(f"APPLICATION_PROTOCOL_DEFINITION('','automotive_design',2000,{context})")
    of_product = step.add(f"PRODUCT_CONTEXT('',{context},'mechanical')")
    product = step.add(f"PRODUCT('Made up','Made up','',({of_product}))")
    formation = step.add(f"PRODUCT_DEFINITION_FORMATION('','',{product})")
    of_design = step.add(f"PRODUCT_DEFINITION_CONTEXT('part definition',{context},'design')")
    design = step.add(f"PRODUCT_DEFINITION('design','',{formation},{of_design})")
    shape = step.add(f"PRODUCT_DEFINITION_SHAPE('','',{design})")
    length = step.add(f"(LENGTH_UNIT()NAMED_UNIT(*){_STEP_UNITS[unit]})")
    angle = step.add("(NAMED_UNIT(*)PLANE_ANGLE_UNIT()SI_UNIT($,.RADIAN.))")
    solid_angle = step.add("(NAMED_UNIT(*)SI_UNIT($,.STERADIAN.)SOLID_ANGLE_UNIT())")
    exact = step.add(f"UNCERTAINTY_MEASURE_WITH_UNIT(LENGTH_MEASURE(1.E-07),{length},'','')")
    space = step.add(
        f"(GEOMETRIC_REPRESENTATION_CONTEXT(3)GLOBAL_UNCERTAINTY_ASSIGNED_CONTEXT(({exact}))"
        f"GLOBAL_UNIT_ASSIGNED_CONTEXT(({length},{angle},{solid_angle}))REPRESENTATION_CONTEXT('',''))"
    )
    origin = f"{step.point((0, 0, 0))},{step.direction((0, 0, 1))},{step.direction((1, 0, 0))}"
    items = [step.add(f"AXIS2_PLACEMENT_3D('',{origin})")]
    styled = []
    for box in boxes:
        solid = _solid(step, box)
        items.append(solid)
        if box.colour is None:
            continue
        colour = step.add(f"COLOUR_RGB('',{','.join(repr(float(n)) for n in box.colour)})")
        filled = step.add(f"FILL_AREA_STYLE('',({step.add(f"FILL_AREA_STYLE_COLOUR('',{colour})")}))")
        sides = [step.add(f"SURFACE_STYLE_FILL_AREA({filled})")]
        if box.transparency:
            seen = step.add(f"SURFACE_STYLE_TRANSPARENT({box.transparency!r})")
            sides.append(step.add(f"SURFACE_STYLE_RENDERING_WITH_PROPERTIES(.NORMAL_SHADING.,{colour},({seen}))"))
        usage = step.add(f"SURFACE_STYLE_USAGE(.BOTH.,{step.add(f"SURFACE_SIDE_STYLE('',({','.join(sides)}))")})")
        styled.append(step.add(f"STYLED_ITEM('',({step.add(f'PRESENTATION_STYLE_ASSIGNMENT(({usage}))')}),{solid})"))
    held = step.add(f"ADVANCED_BREP_SHAPE_REPRESENTATION('',({','.join(items)}),{space})")
    step.add(f"SHAPE_DEFINITION_REPRESENTATION({shape},{held})")
    if styled:
        step.add(f"MECHANICAL_DESIGN_GEOMETRIC_PRESENTATION_REPRESENTATION('',({','.join(styled)}),{space})")
    head = (
        "ISO-10303-21;\nHEADER;\nFILE_DESCRIPTION(('Made up'),'2;1');\n"
        "FILE_NAME('made-up','2026-01-01T00:00:00',(''),(''),'','','');\n"
        "FILE_SCHEMA(('AUTOMOTIVE_DESIGN { 1 0 10303 214 1 1 1 1 }'));\nENDSEC;\nDATA;\n"
    )
    return (head + "\n".join(step.lines) + "\nENDSEC;\nEND-ISO-10303-21;\n").encode("ascii")


#: An IGES file's number and name for its unit.
_IGES_UNITS = {"mm": (2, "MM"), "in": (1, "IN")}


def iges_file(*heights: float, unit: str = "mm", colours: Sequence[int] = ()) -> bytes:
    """An IGES file of flat panels a unit wide, each as tall along Z as its
    height says, side by side along Y. `colours` are IGES's numbers for its
    own colors, a panel each: 2 is red, 4 blue."""
    flag, name = _IGES_UNITS[unit]
    of_file = ["1H,", "1H;", "4Hmade", "4Hmade", "4Hmade", "4Hmade", "32", "38", "6", "308", "15", "4Hmade", "1."]
    of_file += [str(flag), f"{len(name)}H{name}", "1", "0.01", "15H20260101.000000", "1E-06", "1000."]
    of_file += ["4Hmade", "4Hmade", "11", "0", "15H20260101.000000"]
    entities: list[tuple[int, int, str, int]] = []
    for row, height in enumerate(heights):
        near, far = (f"0.,{row}.,{z!r},1.,{row}.,{z!r}" for z in (0.0, float(height)))
        lines = 2 * len(entities) + 1  # where the two lines stand in the directory
        colour = colours[row] if colours else 0
        entities += [(110, 0, near, 0), (110, 0, far, 0), (118, 1, f"{lines},{lines + 2},0,1", colour)]

    def rows(section: str, texts: list[str]) -> list[str]:
        return [f"{text:<72}{section}{number:>7}" for number, text in enumerate(texts, 1)]

    directory, parameters = [], []
    for kind, form, values, colour in entities:
        pointer = 2 * len(parameters) + 1  # its first row in the directory
        first = [kind, len(parameters) + 1, 0, 0, 0, 0, 0, 0]
        directory.append("".join(f"{n:>8}" for n in first) + ("00010000" if kind == 110 else "00000000"))
        directory.append("".join(f"{n:>8}" for n in [kind, 0, colour, 1, form]) + " " * 24 + f"{0:>8}")
        parameters.append(f"{f'{kind},{values};':<64}{pointer:>8}")
    said = ",".join(of_file) + ";"
    general = [said[at : at + 72] for at in range(0, len(said), 72)]
    sections = {"S": ["Made up"], "G": general, "D": directory, "P": parameters}
    ends = "".join(f"{section}{len(texts):>7}" for section, texts in sections.items())
    lines = [line for section, texts in sections.items() for line in rows(section, texts)]
    return ("\n".join([*lines, *rows("T", [ends])]) + "\n").encode("ascii")
