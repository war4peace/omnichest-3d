"""Vendors three.js into omnichest3d/webui/static/three/ for the 3D viewer.

The WebUI loads nothing from the internet (architecture.md, "How a page is built"), so
the viewer's library is committed to the repository - and committed from npm's own
tarball, checked against the registry's integrity hash, rather than copied by hand
from wherever a browser found it. A hand copy is how one nearly vendors jsDelivr's
re-minified files, which are not what npm publishes and cannot be checked against it.

Standard library only. Run it from anywhere and commit what it writes:

    .venv/bin/python tools/vendor_three.py

tests/unit/test_vendored_three.py re-hashes the committed files against
the MANIFEST.json this writes and checks its version against the pin
below, so editing either by hand fails the suite.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import re
import tarfile
import urllib.request
from pathlib import Path

THREE_VERSION = "0.186.0"
REGISTRY = "https://registry.npmjs.org/three"

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DEST = REPO_ROOT / "omnichest3d" / "webui" / "static" / "three"
MANIFEST_NAME = "MANIFEST.json"

#: Member of the npm tarball -> path under the destination. The layout
#: mirrors npm's own, so the importmap's "three/addons/" prefix maps one
#: folder onto one folder and a later add-on needs no importmap change.
FILES = {
    "package/build/three.module.js": "three.module.js",
    "package/build/three.core.js": "three.core.js",
    "package/examples/jsm/controls/OrbitControls.js": "addons/controls/OrbitControls.js",
    "package/examples/jsm/utils/BufferGeometryUtils.js": "addons/utils/BufferGeometryUtils.js",
    "package/LICENSE": "LICENSE",
}

#: What the importmap in templates/partials/viewer_importmap.html relies
#: on: exactly these module specifiers, per file. A release that moves
#: its core under another name would otherwise vendor cleanly and 404 on
#: the first import in the browser.
EXPECTED_IMPORTS = {
    "three.module.js": {"./three.core.js"},
    "three.core.js": set(),
    "addons/controls/OrbitControls.js": {"three"},
    "addons/utils/BufferGeometryUtils.js": {"three"},
}

# A real import or re-export starts its line. The add-ons also show
# `import { X } from 'three/addons/...'` inside their doc comments, which
# sit behind " * " and so never match.
_MODULE_SPECIFIER = re.compile(r"""^(?:import|export)\s[^;]*?\bfrom\s*['"]([^'"]+)['"]""", re.MULTILINE)


def module_imports(source: str) -> set[str]:
    """The module specifiers a JavaScript file imports or re-exports from."""
    return set(_MODULE_SPECIFIER.findall(source))


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fetch(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=120) as response:
        return response.read()


def verify_integrity(data: bytes, integrity: str) -> None:
    """npm's `dist.integrity` is a Subresource Integrity string:
    `<algorithm>-<base64 digest>`."""
    algorithm, _, expected = integrity.partition("-")
    if algorithm not in ("sha512", "sha384", "sha256") or not expected:
        raise SystemExit(f"unrecognized integrity string {integrity!r}")
    actual = base64.b64encode(hashlib.new(algorithm, data).digest()).decode()
    if actual != expected:
        raise SystemExit(f"the tarball does not match the registry's {algorithm}; refusing to vendor it")


def read_members(tarball: bytes) -> dict[str, bytes]:
    """Only the members FILES names, read into memory. Never extractall:
    a tarball's member names are not paths to trust on this disk."""
    found: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as archive:
        for member in archive.getmembers():
            if member.name in FILES and member.isfile():
                handle = archive.extractfile(member)
                assert handle is not None
                found[FILES[member.name]] = handle.read()
    missing = sorted(set(FILES.values()) - set(found))
    if missing:
        raise SystemExit(f"the tarball lacks {missing}")
    return found


def check_imports(files: dict[str, bytes]) -> None:
    for name, expected in EXPECTED_IMPORTS.items():
        actual = module_imports(files[name].decode("utf-8"))
        if actual != expected:
            raise SystemExit(
                f"{name} imports {sorted(actual)}, not {sorted(expected)}: "
                "the importmap would not resolve it"
            )


def _remove_previous(dest: Path) -> None:
    """Removes what the previous MANIFEST.json says this script wrote, and
    nothing else - not the folder wholesale, since --dest can point
    anywhere."""
    manifest_path = dest / MANIFEST_NAME
    if not manifest_path.is_file():
        return
    for name in json.loads(manifest_path.read_text())["files"]:
        (dest / name).unlink(missing_ok=True)
    manifest_path.unlink()
    for directory in sorted((p for p in dest.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
        if not any(directory.iterdir()):
            directory.rmdir()


def write(dest: Path, files: dict[str, bytes], tarball_url: str, integrity: str) -> dict:
    _remove_previous(dest)
    for name, data in files.items():
        path = dest / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    manifest = {
        "version": THREE_VERSION,
        "tarball": tarball_url,
        "integrity": integrity,
        "files": {name: sha256_hex(files[name]) for name in sorted(files)},
    }
    (dest / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dest", type=Path, default=DEFAULT_DEST)
    args = parser.parse_args()

    dist = json.loads(_fetch(f"{REGISTRY}/{THREE_VERSION}"))["dist"]
    tarball = _fetch(dist["tarball"])
    verify_integrity(tarball, dist["integrity"])
    files = read_members(tarball)
    check_imports(files)
    write(args.dest, files, dist["tarball"], dist["integrity"])

    print(f"three.js {THREE_VERSION}: {len(tarball):,}-byte tarball verified against {dist['integrity'][:15]}...")
    for name in sorted(files):
        print(f"  {name}: {len(files[name]) / 1024:,.0f} KiB")


if __name__ == "__main__":
    main()
