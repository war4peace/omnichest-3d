"""Guards that keep the dependency declarations honest.

Same idea as tests/unit/test_docs.py: read the real files, derive the
real answer, compare - rather than restating a list a human has to
remember to update. Four things can drift here and none of them is
noisy when it does:

  * requirements.txt and pyproject.toml hold the same names twice,
  * a new dependency can be added without a pin,
  * a module can be imported that nothing declares, which works fine on
    a developer's machine and fails in a clean image,
  * requires-python can name an interpreter nothing runs on.

The last one is not hypothetical: `import anyio` and a starlette import
in webui/routes_auth.py would otherwise be present only as transitive
dependencies of fastapi.
"""

from __future__ import annotations

import ast
import os
import platform
import re
import sys
import tomllib
from importlib.metadata import packages_distributions
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
REQUIREMENTS = REPO_ROOT / "requirements.txt"
LOCK = REPO_ROOT / "requirements.lock"
BUILD_LOCK = REPO_ROOT / "requirements-build.lock"
PYPROJECT = REPO_ROOT / "pyproject.toml"

_REQUIREMENT = re.compile(r"^([A-Za-z0-9._-]+)\s*==\s*([A-Za-z0-9._+!-]+)\s*$")
_HASH = re.compile(r"^--hash=sha256:[0-9a-f]{64}$")


def _entries(path: Path) -> list[tuple[str, list[str]]]:
    """(the pin, its options) for each requirement in `path`, comments
    skipped and a line ended by a backslash joined to the next, as pip
    reads them: a lock's pin is followed by a `--hash` for each of its
    files (scripts/lock.sh)."""
    lines, held = [], ""
    for raw in path.read_text().splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if line.endswith("\\"):
            held += line[:-1] + " "
            continue
        line = (held + line).strip()
        held = ""
        if line:
            lines.append(line)
    entries = []
    for line in lines:
        pin, *options = line.split()
        entries.append((pin, options))
    return entries


def _pins(path: Path) -> dict[str, str]:
    """{normalised name: version} for every == pin, comments and hashes
    skipped."""
    found = {}
    for pin, _options in _entries(path):
        match = _REQUIREMENT.match(pin)
        assert match, f"{path.name}: {pin!r} is not a `name==version` pin"
        found[_normalise(match.group(1))] = match.group(2)
    return found


def _normalise(name: str) -> str:
    """PEP 503: names compare case-insensitively with -, _ and . equal."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _pyproject_dependencies() -> dict[str, str]:
    raw = tomllib.loads(PYPROJECT.read_text())["project"]["dependencies"]
    found = {}
    for entry in raw:
        match = _REQUIREMENT.match(entry)
        assert match, f"pyproject.toml: {entry!r} is not pinned with =="
        found[_normalise(match.group(1))] = match.group(2)
    return found


def test_requirements_and_pyproject_declare_the_same_versions():
    """Two files holding one list. Whichever a contributor edits, the
    other has to follow."""
    assert _pins(REQUIREMENTS) == _pyproject_dependencies()


def test_every_direct_dependency_is_pinned_exactly():
    """`vtk>=9.4` was resolving to 9.7.0, and vtk's renderer output is
    what a user actually looks at. A floor is not a pin.

    _pins and _pyproject_dependencies assert this per line as they parse,
    so this test is really about the files being non-empty and read at
    all - it fails loudly if either is emptied or renamed.
    """
    declared = _pins(REQUIREMENTS)
    assert len(declared) >= 9
    assert declared == _pyproject_dependencies()


def test_the_lock_covers_every_direct_dependency():
    """The lock is what an image is built from, so a direct dependency
    missing from it is a build that silently resolves something else."""
    locked = _pins(LOCK)
    missing = {name: v for name, v in _pins(REQUIREMENTS).items() if locked.get(name) != v}
    assert not missing, f"requirements.lock disagrees or is missing: {missing}"
    assert len(locked) > len(_pins(REQUIREMENTS)), "the lock should include transitives too"


@pytest.mark.parametrize("lock", [LOCK, BUILD_LOCK], ids=lambda path: path.name)
def test_every_locked_pin_carries_the_hashes_of_its_files(lock):
    """The image installs with `pip install --require-hashes`, which refuses
    a pin without a hash, and a file whose bytes are not the ones locked.
    scripts/lock.sh writes them."""
    entries = _entries(lock)
    assert entries, f"{lock.name} holds no pin"
    for pin, options in entries:
        assert options, f"{lock.name}: {pin} carries no --hash"
        assert all(_HASH.match(option) for option in options), f"{lock.name}: {pin}: {options}"


def test_the_build_lock_pins_what_builds_the_tools_wheel():
    """The image builds the tool's own wheel with --no-build-isolation
    from requirements-build.lock, so the backend [build-system] asks for
    is locked there, at a version it accepts."""
    build = tomllib.loads(PYPROJECT.read_text())["build-system"]
    locked = _pins(BUILD_LOCK)
    for requirement in build["requires"]:
        name, _, floor = requirement.partition(">=")
        version = locked.get(_normalise(name))
        assert version is not None, f"requirements-build.lock does not pin {name}"
        if floor:
            assert tuple(map(int, version.split(".")[:2])) >= tuple(map(int, floor.split(".")[:2]))


def _imported_top_level_modules() -> set[str]:
    """Every top-level module name imported anywhere under omnichest3d/."""
    found: set[str] = set()
    for path in (REPO_ROOT / "omnichest3d").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                found.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                found.add(node.module.split(".")[0])
    return found


def test_every_imported_package_is_declared():
    """A module imported but not declared works on a developer's machine
    - it is installed as somebody else's transitive dependency - and
    fails in a clean image the moment that somebody drops it."""
    declared = set(_pins(REQUIREMENTS))
    distributions = packages_distributions()
    undeclared = set()
    for module in _imported_top_level_modules():
        if module in sys.stdlib_module_names or module == "omnichest3d":
            continue
        providers = {_normalise(d) for d in distributions.get(module, [])}
        if not providers:
            continue  # not installed here; nothing to check against
        if not providers & declared:
            undeclared.add(f"{module} (provided by {sorted(providers)})")
    assert not undeclared, f"imported but not in requirements.txt: {sorted(undeclared)}"


def _requires_python() -> str:
    return tomllib.loads(PYPROJECT.read_text())["project"]["requires-python"]


def test_requires_python_bounds_the_minor_line():
    """`~=`, not `>=`, and the distinction is the whole decision.

    The tool ships as a self-contained Docker image, so it has exactly
    one interpreter. Patch drift inside 3.14 is fine and should need no
    edit anywhere; a MINOR bump should not install silently, because
    that is where wheel availability for this project's compiled
    dependencies changes. A bare floor allows both, and advertises
    versions nothing has ever been built on.
    """
    declared = _requires_python()
    assert re.fullmatch(r"~=\d+\.\d+\.\d+", declared), (
        f"requires-python must be a compatible-release pin like ~=3.14.4, not {declared!r}"
    )


def test_the_running_interpreter_satisfies_requires_python():
    """The declaration and reality, checked against each other - because
    a declaration that names a Python nobody runs is worth nothing.

    `packaging` is not a declared dependency of the app, but pytest
    requires it (`packaging>=22`), so it is present wherever this test
    can execute at all.
    """
    from packaging.specifiers import SpecifierSet

    declared, running = _requires_python(), platform.python_version()
    assert SpecifierSet(declared).contains(running), (
        f"pyproject.toml requires-python is {declared!r} but this is Python {running}. "
        "If the interpreter moved on purpose, update pyproject.toml, the Dockerfile's base image "
        "and the Python version of a CI together."
    )


def test_every_shipped_web_asset_is_package_data():
    """Files, not patterns. `webui/static/*` is one level deep, and nothing
    noticed while static/ held two files; the 3D viewer vendors three.js
    into subfolders, which that pattern would have left out of every built
    wheel with every test green. Path.glob expands `**` the way setuptools
    does."""
    package = REPO_ROOT / "omnichest3d"
    patterns = tomllib.loads(PYPROJECT.read_text())["tool"]["setuptools"]["package-data"]["omnichest3d"]
    covered = {path for pattern in patterns for path in package.glob(pattern) if path.is_file()}
    shipped = {
        path
        for folder in ("webui/static", "webui/templates")
        for path in (package / folder).rglob("*")
        if path.is_file()
    }
    missing = sorted(str(path.relative_to(package)) for path in shipped - covered)
    assert not missing, f"not matched by [tool.setuptools.package-data]: {missing}"


def test_the_manual_is_package_data_where_the_image_puts_it():
    """The image's build copies docs/manual into the package for Help
    (webui/manual.py), which has to look for it there, and the wheel has to
    take the folder's pages and its pictures."""
    from omnichest3d.webui import manual

    package = REPO_ROOT / "omnichest3d"
    inside = manual._IN_THE_PACKAGE.relative_to(package)
    assert f"cp -r docs/manual omnichest3d/{inside} " in (REPO_ROOT / "Dockerfile").read_text()
    patterns = tomllib.loads(PYPROJECT.read_text())["tool"]["setuptools"]["package-data"]["omnichest3d"]
    assert f"{inside}/**/*" in patterns
    if (REPO_ROOT / ".git").exists():
        assert not manual._IN_THE_PACKAGE.exists(), "a copy of the manual in the checkout: only the image has one"
    elif manual._IN_THE_PACKAGE.exists():
        # The image's own tests run where its build made the copy.
        there, here = ({str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}
                       for root in (REPO_ROOT / "docs" / "manual", manual._IN_THE_PACKAGE))
        assert here == there


def test_every_helper_build_is_package_data(tmp_path):
    """A release ships every helper built, so no one who installs it
    compiles anything; `webui/helper/*` matched none of them once each
    platform's build had a folder of its own. Laid out here as
    webui/helper_dist.py lays them out, since a checkout that has built
    nothing has none to check - and as a build from before the folders, a
    Windows one in the folder itself, still served."""
    from omnichest3d.webui import helper_dist

    package = tmp_path / "omnichest3d"
    built = []
    for system in helper_dist.PLATFORMS:
        for name in (helper_dist.PROGRAM_NAMES[system], helper_dist.INFO_NAME, helper_dist.NOTICES_NAME):
            built.append(package / "webui" / "helper" / system / name)
    built.append(package / "webui" / "helper" / helper_dist.PROGRAM_NAME)
    for path in built:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"built")
    patterns = tomllib.loads(PYPROJECT.read_text())["tool"]["setuptools"]["package-data"]["omnichest3d"]
    covered = {path for pattern in patterns for path in package.glob(pattern) if path.is_file()}
    missing = sorted(str(path.relative_to(package)) for path in set(built) - covered)
    assert not missing, f"not matched by [tool.setuptools.package-data]: {missing}"


def test_each_helper_build_writes_its_licences_beside_it():
    """Each helper is one program holding modules whose licences ask
    that their notices go with a copy handed on, and the build wrote the
    program and helper.json alone. The build script writes each name the
    server serves from a platform's folder."""
    from omnichest3d.webui import helper_dist

    script = (REPO_ROOT / "scripts" / "build-helper.sh").read_text()
    for name in (*helper_dist.PROGRAM_NAMES.values(), helper_dist.INFO_NAME, helper_dist.NOTICES_NAME):
        assert name in script, f"scripts/build-helper.sh writes no {name}"
    assert 'mv -f "$notices_tmp" "$dest/THIRD-PARTY-NOTICES.txt"' in script
    mac = (REPO_ROOT / "scripts" / "build-mac-app.sh").read_text()
    assert "Contents/Resources/THIRD-PARTY-NOTICES.txt" in mac, "the Mac's zip holds the app alone"


def test_what_is_installed_is_what_the_lock_pins():
    """A lock nothing compares itself against is a document, not a lock.

    Six pins had drifted from the venv the live server and every test
    run actually use - `pydantic 2.13.4` against a pinned 2.13.5, and
    five more - so the set being tested was a set no image would ever be
    built from. `pip check` could not see it either: the egg-info it
    reads predated four of the pins.

    An absent package is skipped rather than failed: this file is also
    read on a machine that has the dev tools and not the runtime, and a
    missing package is what `test_every_import_is_declared` is for.
    """
    from importlib.metadata import PackageNotFoundError, version

    drifted = []
    for name, pinned in _pins(LOCK).items():
        try:
            installed = version(name)
        except PackageNotFoundError:
            continue
        if installed != pinned:
            drifted.append(f"{name}: lock pins {pinned}, {installed} is installed")

    assert not drifted, (
        "the running environment is not what requirements.lock says:\n  "
        + "\n  ".join(sorted(drifted))
        + "\nRe-sync it with: .venv/bin/pip install -r requirements.lock -r requirements-dev.txt"
        + " && .venv/bin/pip install --no-deps -e ."
    )


def test_every_variable_the_image_sets_is_one_the_tool_reads():
    """An OMNICHEST_* name the tool does not know stops it, so one misspelt in
    the Dockerfile's ENV or set by its entrypoint would stop every container at
    its start."""
    from omnichest3d.config import KNOWN_ENV_VARS

    dockerfile = (REPO_ROOT / "Dockerfile").read_text()
    entrypoint = (REPO_ROOT / "docker" / "entrypoint.sh").read_text()
    named = set(re.findall(r"\b(OMNICHEST_[A-Z_]+)=", dockerfile + entrypoint))
    assert {"OMNICHEST_STL_OUT_PATH", "OMNICHEST_CONFIG_PATH", "OMNICHEST_BACKUP_PATH"} <= named
    assert named <= set(KNOWN_ENV_VARS), sorted(named - set(KNOWN_ENV_VARS))


def test_a_command_in_the_containers_console_runs_as_the_server_does():
    """A console is root's and has none of what the entrypoint set, so
    `omnichest3d user password` typed there would look for the database in
    /config though it is in /database, and leave root's files in the app
    data. The image's `omnichest3d` therefore goes through the entrypoint,
    and the server starts the program itself."""
    dockerfile = (REPO_ROOT / "Dockerfile").read_text()
    program = "/opt/omnichest3d/bin/omnichest3d"
    folder = re.search(r"^COPY docker/omnichest3d\.sh (\S+)/omnichest3d$", dockerfile, re.M).group(1)
    assert re.findall(r"^ENV PATH=([^:]+):\$PATH", dockerfile, re.M)[-1] == folder

    console = REPO_ROOT / "docker" / "omnichest3d.sh"
    assert os.access(console, os.X_OK)
    assert console.read_text().splitlines()[-1] == f'exec omnichest3d-entrypoint {program} "$@"'
    assert f'CMD ["{program}", "serve"]' in dockerfile
    # The folders that are not mapped are the server's log's to say.
    assert '"${2:-}" = serve' in (REPO_ROOT / "docker" / "entrypoint.sh").read_text()


# --- the Unraid template ---

#: The folders the image itself names (its ENV and its entrypoint), each a
#: Path in the template; libraries and print folders are mapped under
#: /libraries and /prints, one Path each.
IMAGE_FOLDERS = {"/config", "/database", "/backups", "/external-backups", "/downloads", "/scratch"}


def _template():
    import xml.etree.ElementTree as ET

    return ET.parse(REPO_ROOT / "docker" / "unraid-template.xml").getroot()


def _fields(kind: str) -> dict:
    return {field.get("Target"): field for field in _template().findall("Config") if field.get("Type") == kind}


def _image_text() -> str:
    return (REPO_ROOT / "Dockerfile").read_text() + (REPO_ROOT / "docker" / "entrypoint.sh").read_text()


def test_the_template_maps_each_folder_the_image_reads():
    """Every folder the tool needs is a template Path, since a folder
    the container does not map cannot be set on Admin → Settings. The
    required ones are those the entrypoint warns about, and the one
    library at least."""
    paths = _fields("Path")
    fixed = {target for target in paths if not target.startswith(("/libraries/", "/prints/"))}
    assert fixed == IMAGE_FOLDERS
    assert all(folder in _image_text() for folder in IMAGE_FOLDERS)
    assert sorted(target.split("/")[1] for target in set(paths) - fixed) == ["libraries", "prints"]

    warned = set(re.findall(r"^for folder in (/config /downloads /scratch); do$", _image_text(), re.M)[0].split())
    required = {target for target, field in paths.items() if field.get("Required") == "true"}
    assert required == warned | {target for target in paths if target.startswith("/libraries/")}


def test_an_optional_folder_left_empty_is_not_mapped():
    """Unraid maps a Path's Default when its value is empty, and skips a
    Path with neither (Helpers.php, xmlToCommand). Backups, external
    backups, the database and print folders mean something by being
    unmapped, so none of them has a default."""
    for target, field in _fields("Path").items():
        if field.get("Required") == "false":
            assert field.get("Default") == "" and not (field.text or "").strip(), target


def test_every_variable_the_template_sets_is_one_the_image_reads():
    """The folders, the port, PUID, PGID and the Spoolman address,
    nothing more; an OMNICHEST_* name the tool does not know stops it."""
    from omnichest3d.config import KNOWN_ENV_VARS

    variables = _fields("Variable")
    assert set(variables) == {"PUID", "PGID", "OMNICHEST_SPOOLMAN_URL"}
    assert "OMNICHEST_SPOOLMAN_URL" in KNOWN_ENV_VARS
    for name in ("PUID", "PGID"):
        default = re.search(rf"\b{name}=(\d+)", _image_text()).group(1)
        assert variables[name].get("Default") == default


def test_the_template_publishes_the_port_the_image_exposes():
    port = re.search(r"^EXPOSE (\d+)$", _image_text(), re.M).group(1)
    assert set(_fields("Port")) == {port}
    assert _fields("Port")[port].get("Default") == port
    assert f"[PORT:{port}]" in _template().findtext("WebUI")


def test_the_template_keeps_the_rules_of_unraids_catalog():
    """Unraid refuses a template with a picture on another host and asks for
    plain text in the overview, its own categories, a place for help, and the
    starting values in Default with the elements empty. Unraid fills an empty
    element from Default when it reads the template (Helpers.php, xmlToVar)."""
    template = _template()
    overview = template.findtext("Overview")
    assert overview.strip() and not re.search(r"\*\*|`|\]\(|<|^#", overview, re.M)
    assert set(template.findtext("Category").split()) <= {"Productivity:", "Tools:Utilities"}
    assert template.findtext("Support").startswith("https://") and template.findtext("Project").startswith("https://")
    assert len(template.findall("ExtraSearchTerms")) == 1

    on_github = "https://raw.githubusercontent.com/war4peace/"
    assert template.findtext("Icon").startswith(on_github)
    pictures = [picture.text for picture in template.findall("Screenshot")]
    assert pictures
    for picture in pictures:
        assert picture.startswith(on_github + "omnichest-3d/main/"), picture
        assert (REPO_ROOT / picture.removeprefix(on_github + "omnichest-3d/main/")).is_file(), picture

    attributes = {"Name", "Target", "Default", "Mode", "Description", "Type", "Display", "Required", "Mask"}
    for field in template.findall("Config"):
        assert set(field.attrib) == attributes, field.get("Name")
        assert not (field.text or "").strip(), field.get("Name")


def test_the_extra_parameters_are_read_as_unraid_reads_them():
    """Unraid adds `--pids-limit 2048` unless the extra parameters match
    its own pattern, `--pids-limit (\\d+)`, with a space. The tool uses
    every CPU's threads, so the container's limit is raised. A 60-second
    stop, half Docker's usual CPU share of 1,024, no memory limit, Bridge."""
    extra = _template().findtext("ExtraParams")
    assert int(re.search(r"--pids-limit (\d+)", extra).group(1)) == 8192
    assert "--stop-timeout=60" in extra.split()
    assert "--cpu-shares=512" in extra.split()
    assert "--memory" not in extra
    assert _template().findtext("Network") == "bridge"
