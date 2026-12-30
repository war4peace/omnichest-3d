"""A .3mf's points and triangles read by the C library, against the XML
parser's reading of the same text. scripts/check.sh builds the library before
these run; they fail rather than skip without it, so a broken build is seen."""

from __future__ import annotations

import random
import threading
import zipfile
from pathlib import Path

import numpy as np
import pytest

from omnichest3d import config as config_module
from omnichest3d.rendering import threemf_mesh, threemf_text

_VERTICES = (
    '<vertex x="0" y="-0" z="1.5"/>\n<vertex z=\'-2.5e-3\' x="12.0739999" y="1E2" />\r\n\t'
    '<vertex x="123456789.123456789" y="0.1" z="1e999"/><vertex y="3"></vertex>'
)
_TRIANGLES = (
    '<triangle v1="0" v2="1" v3="2"/><triangle v1="1" v2="2" v3="3" pid="4" p1="0" paint_color="8"/>'
    '<triangle v3="3" v2="1" v1="0" slic3rpe:mmu_segmentation="1C"/>'
    '<triangle v1="0" v2="2" v3="3" slic3rpe:mmu_segmentation="0" paint_color="8"/>'
    '<triangle v1="0" v2="2" v3="3" paint_color="">\n </triangle>'
)


@pytest.fixture(autouse=True)
def _fresh_library():
    threemf_text.library.cache_clear()
    yield
    threemf_text.library.cache_clear()


@pytest.fixture
def parsed_again(monkeypatch) -> list[str]:
    """The parts the XML parser read, the library having refused them."""
    parts: list[str] = []
    real = threemf_mesh._read_document

    def read(events, scanner=None):
        if scanner is None:
            parts.append("part")
        return real(events, scanner)

    monkeypatch.setattr(threemf_mesh, "_read_document", read)
    return parts


def _model(vertices: str = _VERTICES, triangles: str = _TRIANGLES, *, before: str = "") -> str:
    return (
        f'<?xml version="1.0" encoding="UTF-8"?>{before}<model xmlns="core" xmlns:slic3rpe="paint">'
        '<metadata name="a > b">&lt;vertices> \u00e9</metadata><!-- <vertices> --><resources>'
        f'<object id="1"><mesh><vertices>{vertices}</vertices><triangles>{triangles}</triangles></mesh></object>'
        '<object id="2"><mesh><vertices/><triangles></triangles></mesh></object>'
        '<object id="3"><components><component objectid="1" transform="1 0 0 0 1 0 0 0 1 5 6 7"/></components></object>'
        '</resources><build><item objectid="3"/><item objectid="2"/><item objectid="1"/></build></model>'
    )


def _write(path: Path, parts: dict[str, str | bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        for name, text in parts.items():
            z.writestr(name, text)
    return path


def _read(path: Path, *, cores: int = 1):
    """Everything placements() found, in a form that compares, or the error."""
    try:
        with zipfile.ZipFile(path) as archive:
            found, problems = threemf_mesh.placements(archive, cores=cores)
    except Exception as e:  # noqa: BLE001 - the error is what is compared
        return f"{type(e).__name__}: {e}"
    return problems, [
        (
            place.item_id, place.instance, place.part_id, place.m.tobytes(), place.t.tobytes(),
            *(
                (kept.dtype.str, kept.shape, kept.tobytes())
                for kept in (place.mesh.vertices, place.mesh.triangles, place.mesh.painted, place.mesh.codes)
            ),
            place.mesh.code_texts,
        )
        for place in found
    ]  # fmt: skip


def _by_the_parser(path: Path, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(threemf_text, "library", lambda: None)
        return _read(path)


def test_the_library_is_built():
    """check.sh builds it; without it every other test here says less."""
    assert threemf_text.library() is not None


@pytest.mark.parametrize("piece", [1, 7, 64, 1 << 20])
def test_the_library_reads_what_the_parser_reads(tmp_path, monkeypatch, parsed_again, piece):
    """Wherever the text is cut: a piece can end inside a number."""
    path = _write(tmp_path / "part.3mf", {"3D/3dmodel.model": _model()})
    expected = _by_the_parser(path, monkeypatch)
    parsed_again.clear()
    monkeypatch.setattr(threemf_mesh, "_PIECE_BYTES", piece)

    assert _read(path) == _read(path, cores=4) == expected
    assert not parsed_again
    problems, places = expected
    assert problems == [] and len(places) == 3
    assert places[0][-1] == ["8", "1C"]


def test_a_number_is_the_one_python_reads(tmp_path, parsed_again):
    """To the last bit: the thumbnails and the copies people print are made
    of these."""
    choose = random.Random(3)
    texts = ["0.1", "5.", ".5", "+7", "-0", "1e-320", "4.9e-324", "1e23", "9007199254740993", "0." + "0" * 40 + "1"]
    for _ in range(3000):
        digits = "".join(choose.choices("0123456789", k=choose.randrange(1, 22)))
        dot = choose.randrange(len(digits) + 1)
        text = choose.choice(["", "-"]) + digits[:dot] + "." + digits[dot:]
        texts.append(text + (f"e{choose.randrange(-40, 40)}" if choose.random() < 0.3 else ""))
    vertices = "".join(f'<vertex x="{text}"/>' for text in texts)
    path = _write(tmp_path / "part.3mf", {"3D/3dmodel.model": _model(vertices)})

    with zipfile.ZipFile(path) as archive:
        found, _problems = threemf_mesh.placements(archive)

    assert found[0].mesh.vertices[:, 0].tolist() == [float(text) for text in texts]
    assert not parsed_again


@pytest.mark.parametrize(
    "text",
    [
        _model(_VERTICES + "<!-- a note -->"),
        _model(_VERTICES + '<vertex x="1">one</vertex>'),
        _model(_VERTICES + '<vertex x="1"></vertices>'),
        _model(_VERTICES + '<vertex x=" 1 "/>'),
        _model(_VERTICES + '<vertex x="1_000"/>'),
        _model(_VERTICES + '<vertex x="nan"/>'),
        _model(triangles=_TRIANGLES + '<triangle v1="0" v2="1" v3="2" paint_color="&#56;"/>'),
        _model(triangles=_TRIANGLES + '<triangle v1="0" v2="1" v3="2" note="\u00e9"/>'),
        _model(before="<!DOCTYPE model>"),
        _model().replace("UTF-8", "UTF-16").encode("utf-16"),
        # These the parser refuses, and says why.
        _model(_VERTICES + '<vertex x="1" x="2"/>'),
        _model(_VERTICES + '<vertex x="one"/>'),
        _model(_VERTICES + '<vertex x="1"'),
        _model(triangles=_TRIANGLES + '<triangle v1="0" v2="1"/>'),
        _model(triangles=_TRIANGLES + '<triangle v1="0" v2="1" v3="2.0"/>'),
        _model()[:-20],
        _model() + "<",
        "",
    ],
)
def test_text_the_library_does_not_know_is_the_parsers(tmp_path, monkeypatch, parsed_again, text):
    path = _write(tmp_path / "part.3mf", {"3D/3dmodel.model": text})
    expected = _by_the_parser(path, monkeypatch)
    parsed_again.clear()

    assert _read(path) == expected
    assert parsed_again


def _project(tmp_path: Path, *, missing: bool = False) -> Path:
    """Four parts, as Bambu Studio writes them, each of its own size."""
    names = [f"/3D/Objects/object_{n}.model" for n in range(1, 5)]
    parts = {
        name.lstrip("/"): _model(f'<vertex x="{n}"/>' * (3 + n), '<triangle v1="0" v2="1" v3="2" paint_color="4"/>' * n)
        for n, name in enumerate(names, start=1)
    }
    components = "".join(f'<component objectid="1" p:path="{name}"/>' for name in names)
    parts["3D/3dmodel.model"] = (
        f'<model xmlns:p="production"><resources><object id="9"><components>{components}</components></object>'
        '</resources><build><item objectid="9"/></build></model>'
    )
    if missing:
        del parts["3D/Objects/object_3.model"]
    return _write(tmp_path / "project.3mf", parts)


@pytest.mark.parametrize("missing", [False, True])
def test_parts_read_side_by_side_are_the_same_parts(tmp_path, missing):
    path = _project(tmp_path, missing=missing)

    problems, places = _read(path)

    assert _read(path, cores=4) == (problems, places)
    assert len(places) == (3 if missing else 4)
    assert [("object_3" in problem) for problem in problems] == ([True] if missing else [])


def test_a_part_whose_unpacking_fails_leaves_no_thread_behind(tmp_path, monkeypatch):
    path = _project(tmp_path)
    data = bytearray(path.read_bytes())
    # One letter of the second part's text, which its checksum then denies.
    at = data.index(b'<vertex x="2"/>') + len('<vertex x="')
    data[at : at + 1] = b"7"
    path.write_bytes(data)
    monkeypatch.setattr(threemf_mesh, "_PIECE_BYTES", 16)

    problems, places = _read(path, cores=4)

    assert len(places) == 3
    assert len(problems) == 1 and "object_2" in problems[0] and "CRC" in problems[0]
    assert not [thread for thread in threading.enumerate() if thread.name == "unpack-3mf"]


def test_a_mesh_outlives_what_read_it(tmp_path):
    """Its numbers are the library's memory, which goes with the last use of
    them and not before."""
    path = _write(tmp_path / "part.3mf", {"3D/3dmodel.model": _model()})
    with zipfile.ZipFile(path) as archive:
        kept = threemf_mesh.placements(archive)[0][0].mesh.triangles[1:]
    for _ in range(20):
        _read(path)

    assert np.array_equal(kept, [[1, 2, 3], [0, 1, 3], [0, 2, 3], [0, 2, 3]])


def test_without_the_library_the_parser_reads_and_the_log_says_so_once(tmp_path, monkeypatch, caplog, parsed_again):
    path = _write(tmp_path / "part.3mf", {"3D/3dmodel.model": _model()})
    expected = _read(path)
    monkeypatch.setattr(config_module, "THREEMF_LIBRARY", tmp_path / "missing.so")
    threemf_text.library.cache_clear()

    assert _read(path) == _read(path) == expected
    assert len(parsed_again) == 2
    said = [record.message for record in caplog.records]
    assert len(said) == 1 and "scripts/build-readers.sh" in said[0]
