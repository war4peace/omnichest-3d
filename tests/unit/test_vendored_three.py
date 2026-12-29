"""The vendored three.js is exactly what tools/vendor_three.py fetched
and verified.

Nothing in the browser notices a hand-edited or half-updated copy until
a page fails to import - so these read the committed files back and
check them against the manifest the script wrote, and against the module
specifiers the importmap in partials/viewer_importmap.html resolves.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
THREE_DIR = REPO_ROOT / "omnichest3d" / "webui" / "static" / "three"


def _script():
    spec = importlib.util.spec_from_file_location("vendor_three", REPO_ROOT / "tools" / "vendor_three.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _manifest() -> dict:
    return json.loads((THREE_DIR / "MANIFEST.json").read_text())


def test_the_manifest_names_the_pinned_version():
    assert _manifest()["version"] == _script().THREE_VERSION


def test_every_vendored_file_matches_its_manifest_hash():
    for name, expected in _manifest()["files"].items():
        assert hashlib.sha256((THREE_DIR / name).read_bytes()).hexdigest() == expected, name


def test_the_manifest_lists_every_file_the_script_vendors():
    assert set(_manifest()["files"]) == set(_script().FILES.values())


def test_nothing_unlisted_sits_in_the_vendored_folder():
    on_disk = {path.relative_to(THREE_DIR).as_posix() for path in THREE_DIR.rglob("*") if path.is_file()}
    assert on_disk == set(_manifest()["files"]) | {"MANIFEST.json"}


def test_each_module_imports_exactly_what_the_importmap_resolves():
    script = _script()
    for name, expected in script.EXPECTED_IMPORTS.items():
        assert script.module_imports((THREE_DIR / name).read_text()) == expected, name


def test_the_import_scan_ignores_imports_shown_in_doc_comments():
    """OrbitControls.js shows its own import path in a doc comment.
    Counting that would make the check above pass or fail for the wrong
    reason."""
    source = (
        "/**\n"
        " * import { OrbitControls } from 'three/addons/controls/OrbitControls.js';\n"
        " */\n"
        "import {\n\tVector3,\n\tSpherical\n} from 'three';\n"
    )
    assert _script().module_imports(source) == {"three"}


def test_the_licence_is_mit():
    assert (THREE_DIR / "LICENSE").read_text().startswith("The MIT License")
