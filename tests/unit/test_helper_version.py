"""The helper's version is its own, not the tool's, and each platform's own, the Mac's too.

`scripts/build-helper.sh` read `pyproject.toml`, so every release of the tool gave an unchanged
helper a new number, and every computer was offered it as an update. It reads
`helper/VERSION.<platform>` now, and stamps each build with the last commit to what THAT build
compiles, so a change to the Linux helper alone offers no Windows computer an update. A helper that
changed since the last release takes the number of the release it changes in, the branch's, so its
number says which release of the tool it goes with. These run the real script in a scratch
repository, with a stand-in for Go that writes the program, lists each platform's files as `go list`
would, and records what it was asked, so what is checked is what the script would stamp into a
build.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

#: The developer notes' "Branches and versions": 0.x.y, or 0.x.y.1 for an
#: emergency patch.
VERSION = re.compile(r"^\d+\.\d+\.\d+(\.\d+)?$")

#: Go, as far as the script asks it: a build writes the program, and a
#: list names the platform's own files (`*_<GOOS>.go`) and the shared one,
#: as `go list -deps` would with that GOOS. Asked for modules
#: (scripts/helper-notices.sh), it names one module, and one more on
#: Linux, each in a folder holding its licence, and its own folder
#: holds Go's.
FAKE_GO = """#!/usr/bin/env bash
echo "GOOS=$GOOS GOARCH=$GOARCH CGO_ENABLED=$CGO_ENABLED $@" >> "$FAKE_GO_LOG"
case "$1" in
    build)
        while [ $# -gt 0 ]; do
            if [ "$1" = -o ]; then printf 'program' > "$2"; fi
            shift
        done
        ;;
    env)
        case "$2" in
            GOROOT) echo "$FAKE_MODULES/goroot" ;;
            GOVERSION) echo go1.27.1 ;;
        esac
        ;;
    list)
        case "$*" in
            *.Module*)
                echo "example.com/tray v1.2.0 $FAKE_MODULES/tray"
                if [ "$GOOS" = linux ]; then echo "example.com/dbus v5.1.0 $FAKE_MODULES/dbus"; fi
                ;;
            *)
                for f in "$PWD"/*_"$GOOS".go "$PWD"/shared.go; do
                    if [ -e "$f" ]; then echo "$f"; fi
                done
                ;;
        esac
        ;;
esac
"""

#: The test Mac, as far as the script asks it: whether it answers over
#: SSH, and building the app (scripts/build-mac-app.sh VERSION BUILT_AT
#: OUT.zip), which writes a zip that is the same bytes for one version and
#: time unless FAKE_MAC_NOISE says otherwise. Nothing here reaches a Mac.
FAKE_SSH = """#!/usr/bin/env bash
if [ "$FAKE_MAC" = up ]; then exit 0; fi
echo "ssh: connect to host helper-mac port 22: Operation timed out" >&2
exit 255
"""
FAKE_MAC_APP = """#!/usr/bin/env bash
echo "MAC $@" >> "$FAKE_GO_LOG"
printf 'zip %s %s %s' "$1" "$2" "$FAKE_MAC_NOISE" > "$3"
"""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def scratch(tmp_path):
    """A repository holding the build script, a pyproject.toml saying
    another version, and a helper/ with a file each platform compiles
    alone and one both do."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy(REPO_ROOT / "scripts" / "build-helper.sh", repo / "scripts" / "build-helper.sh")
    shutil.copy(REPO_ROOT / "scripts" / "helper-notices.sh", repo / "scripts" / "helper-notices.sh")
    for module, text in {"goroot": "Go's licence", "tray": "The tray's licence", "dbus": "D-Bus' licence"}.items():
        (tmp_path / "modules" / module).mkdir(parents=True)
        (tmp_path / "modules" / module / "LICENSE").write_text(text + "\n")
    (repo / "scripts" / "build-mac-app.sh").write_text(FAKE_MAC_APP)
    (repo / "scripts" / "build-mac-app.sh").chmod(0o755)
    (repo / "pyproject.toml").write_text('[project]\nname = "omnichest3d"\nversion = "9.9.9"\n')
    helper = repo / "helper"
    (helper / "winres").mkdir(parents=True)
    (helper / "winres" / "winres.json").write_text("{}\n")
    for name, text in {
        "main_windows.go": "package main\n",
        "main_linux.go": "package main\n",
        "main_darwin.go": "package main\n",
        "shared.go": "package main\n",
        "go.mod": "module x\n",
        "go.sum": "",
        "VERSION.windows": "0.1.1\n",
        "VERSION.linux": "0.1.3\n",
        "VERSION.darwin": "0.1.4\n",
    }.items():
        (helper / name).write_text(text)
    for size in (16, 32, 64, 128, 256):
        (helper / "winres" / f"icon-{size}.png").write_bytes(b"png")
    (repo / "omnichest3d" / "webui").mkdir(parents=True)
    go = tmp_path / "go"
    go.write_text(FAKE_GO)
    go.chmod(0o755)
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "ssh").write_text(FAKE_SSH)
    (tmp_path / "bin" / "ssh").chmod(0o755)
    _git(repo, "init", "-q")
    _commit(repo, "helper")
    return repo, go, tmp_path / "go.log"


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "log", "-1", "--format=%h")


def _build(
    repo: Path, go: Path, log: Path, *args: str, mac: str = "up", noise: str = ""
) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(repo / "scripts" / "build-helper.sh"), *args],
        env={
            "PATH": f"{go.parent / 'bin'}:/usr/bin:/bin",
            "GO": str(go),
            "PYTHON": sys.executable,
            "FAKE_GO_LOG": str(log),
            "FAKE_MODULES": str(log.parent / "modules"),
            "FAKE_MAC": mac,
            "FAKE_MAC_NOISE": noise,
        },
        capture_output=True,
        text=True,
    )


def _info(repo: Path, platform: str) -> dict:
    return json.loads((repo / "omnichest3d" / "webui" / "helper" / platform / "helper.json").read_text())


@pytest.mark.parametrize("platform", ["windows", "linux", "darwin"])
def test_each_platform_s_version_file_holds_a_version(platform):
    assert VERSION.match((REPO_ROOT / "helper" / f"VERSION.{platform}").read_text().strip())


def test_a_helper_changed_on_this_branch_carries_its_number():
    """All three changed on 0.2.0-experimental with the notification of a
    library that is ready, so they took 0.2.0."""
    for platform, version in (("windows", "0.2.0"), ("linux", "0.2.0"), ("darwin", "0.2.0")):
        assert (REPO_ROOT / "helper" / f"VERSION.{platform}").read_text().strip() == version


def test_every_mac_build_has_one_id_and_the_build_checks_it():
    """MacOS keeps the helper's leave to use the local network by the
    program's ID, so a build with another is cut off. The Mac's linker
    cannot be asked here; the script asks it."""
    script = (REPO_ROOT / "scripts" / "build-mac-app.sh").read_text()
    assert f'app_id="{str(uuid.uuid5(uuid.NAMESPACE_DNS, "org.omnichest3d.helper")).upper()}"' in script
    assert "-B 0x${app_id//-/}" in script
    assert '[ "$built_id" != "$app_id" ]' in script


def test_each_build_takes_its_own_version_not_the_tool_s(scratch):
    repo, go, log = scratch
    result = _build(repo, go, log)
    assert result.returncode == 0, result.stderr
    commit = _git(repo, "log", "-1", "--format=%h")
    windows, linux = _info(repo, "windows"), _info(repo, "linux")
    assert windows["version"] == f"0.1.1+{commit}" and windows["go"] == "windows/amd64"
    assert linux["version"] == f"0.1.3+{commit}" and linux["go"] == "linux/amd64"
    calls = log.read_text()
    assert f"--product-version 0.1.1+{commit} --file-version 0.1.1.0" in calls
    assert f"-X main.version=0.1.1+{commit}" in calls and f"-X main.version=0.1.3+{commit}" in calls
    assert "9.9.9" not in calls + json.dumps(windows) + json.dumps(linux)
    assert (repo / "omnichest3d" / "webui" / "helper" / "windows" / "OmniChest3D-Helper.exe").exists()
    program = repo / "omnichest3d" / "webui" / "helper" / "linux" / "OmniChest3D-Helper"
    assert program.exists() and program.stat().st_mode & 0o111


def test_each_build_writes_the_licences_of_what_it_compiles_beside_it(scratch):
    """Each licence asks that its notice go with a copy handed on, and
    the build wrote the program and helper.json alone. Each platform's
    notices name the modules its own build compiles, as `go list -deps`
    finds them, and Go."""
    repo, go, log = scratch
    result = _build(repo, go, log)
    assert result.returncode == 0, result.stderr
    for platform in ("windows", "linux", "darwin"):
        notices = (repo / "omnichest3d" / "webui" / "helper" / platform / "THIRD-PARTY-NOTICES.txt").read_text()
        assert "Go's licence" in notices and "The tray's licence" in notices, platform
        assert "example.com/tray v1.2.0: LICENSE" in notices, platform
        assert ("D-Bus' licence" in notices) is (platform == "linux"), platform


def test_a_module_with_no_licence_stops_the_build(scratch):
    """A copy handed on without a notice it owes is what this is for, so
    a module whose licence cannot be found is not built around."""
    repo, go, log = scratch
    (log.parent / "modules" / "tray" / "LICENSE").unlink()
    result = _build(repo, go, log, "linux")
    assert result.returncode != 0
    assert "example.com/tray v1.2.0 has no license file" in result.stderr
    # Before anything served changes.
    assert not (repo / "omnichest3d" / "webui" / "helper" / "linux").exists() or not list(
        (repo / "omnichest3d" / "webui" / "helper" / "linux").iterdir()
    )


def test_a_linux_only_change_leaves_the_windows_build_as_it_was(scratch):
    """A Linux-only change is offered to Linux computers, and the
    Windows build comes out the same."""
    repo, go, log = scratch
    assert _build(repo, go, log).returncode == 0
    windows_before, linux_before = _info(repo, "windows"), _info(repo, "linux")

    (repo / "helper" / "main_linux.go").write_text("package main\n\n// changed\n")
    change = _commit(repo, "linux only")
    assert _build(repo, go, log).returncode == 0

    assert _info(repo, "windows") == windows_before
    assert _info(repo, "linux")["version"] == f"0.1.3+{change}" != linux_before["version"]


def test_a_change_both_compile_moves_both(scratch):
    repo, go, log = scratch
    (repo / "helper" / "shared.go").write_text("package main\n\n// changed\n")
    change = _commit(repo, "shared")
    assert _build(repo, go, log).returncode == 0
    assert _info(repo, "windows")["version"] == f"0.1.1+{change}"
    assert _info(repo, "linux")["version"] == f"0.1.3+{change}"


def test_a_file_deleted_from_one_platform_moves_that_platform(scratch):
    """A deleted file is not among the files left, so its folder is
    asked about deletions as well."""
    repo, go, log = scratch
    (repo / "helper" / "extra_linux.go").write_text("package main\n")
    _commit(repo, "extra")
    assert _build(repo, go, log).returncode == 0
    windows_before = _info(repo, "windows")

    (repo / "helper" / "extra_linux.go").unlink()
    deleted = _commit(repo, "removed")
    assert _build(repo, go, log).returncode == 0

    assert _info(repo, "linux")["version"] == f"0.1.3+{deleted}"
    # The same folder holds Windows' main, so a deletion there is counted
    # for Windows too: one release's unneeded update, never a missed one.
    assert _info(repo, "windows")["version"] in (windows_before["version"], f"0.1.1+{deleted}")


def _mac_zip(repo: Path) -> Path:
    return repo / "omnichest3d" / "webui" / "helper" / "darwin" / "OmniChest3D-Helper-Mac.zip"


def test_the_mac_build_takes_its_own_version_and_is_built_on_the_mac(scratch):
    repo, go, log = scratch
    result = _build(repo, go, log)
    assert result.returncode == 0, result.stderr
    commit = _git(repo, "log", "-1", "--format=%h")
    when = _git(repo, "log", "-1", "--format=%cI")
    mac = _info(repo, "darwin")
    assert mac["version"] == f"0.1.4+{commit}" and mac["go"] == "darwin/arm64" and mac["built_at"] == when
    assert _mac_zip(repo).read_text() == f"zip 0.1.4+{commit} {when} "
    assert mac["size"] == _mac_zip(repo).stat().st_size
    calls = log.read_text()
    # Listed with CGO on, or the menu bar's file would be left out.
    assert "GOOS=darwin GOARCH=arm64 CGO_ENABLED=1 list" in calls
    assert f"MAC 0.1.4+{commit} {when} " in calls
    # Last, after Windows and Linux.
    assert calls.index("GOOS=windows") < calls.index("MAC ") and calls.index("GOOS=linux") < calls.index("MAC ")


@pytest.mark.parametrize("changed", ["helper/main_darwin.go", "scripts/build-mac-app.sh", "helper/winres/icon-128.png"])
def test_a_mac_only_change_leaves_windows_and_linux_as_they_were(scratch, changed):
    """What only the Mac's build is made of - its Go, the script that
    puts its app together, its icon's pictures - moves the Mac's version
    alone."""
    repo, go, log = scratch
    assert _build(repo, go, log).returncode == 0
    windows_before, linux_before = _info(repo, "windows"), _info(repo, "linux")

    with open(repo / changed, "a") as f:
        f.write("\n# changed\n")
    change = _commit(repo, "mac only")
    assert _build(repo, go, log).returncode == 0

    assert _info(repo, "darwin")["version"] == f"0.1.4+{change}"
    if changed != "helper/winres/icon-128.png":
        assert _info(repo, "windows") == windows_before
    assert _info(repo, "linux") == linux_before


def test_a_mac_that_does_not_answer_stops_only_its_build(scratch):
    repo, go, log = scratch
    result = _build(repo, go, log, mac="down")
    assert result.returncode == 1
    assert "the Mac (helper-mac) did not answer over SSH, so the Mac helper was not built" in result.stderr
    assert "Operation timed out" in result.stderr
    assert _info(repo, "windows")["go"] == "windows/amd64" and _info(repo, "linux")["go"] == "linux/amd64"
    assert not _mac_zip(repo).exists() and "MAC " not in log.read_text()


def test_a_rebuild_of_the_commit_served_that_is_not_the_same_keeps_the_zip_served(scratch):
    """Two builds of one commit were the same bytes when measured; one
    that is not leaves the zip whose hash people have."""
    repo, go, log = scratch
    assert _build(repo, go, log, "mac").returncode == 0
    served, info = _mac_zip(repo).read_bytes(), _info(repo, "darwin")

    result = _build(repo, go, log, "mac", noise="differs")
    assert result.returncode == 0
    kept = "is not the same bytes as the one served, built from the same commit: the one served is kept"
    assert kept in result.stderr
    assert _mac_zip(repo).read_bytes() == served and _info(repo, "darwin") == info
    assert not list(_mac_zip(repo).parent.glob("*.new"))

    # The same bytes again are simply the build.
    assert _build(repo, go, log, "mac").returncode == 0 and _mac_zip(repo).read_bytes() == served


def test_one_platform_can_be_built_alone(scratch):
    repo, go, log = scratch
    result = _build(repo, go, log, "linux")
    assert result.returncode == 0, result.stderr
    assert not (repo / "omnichest3d" / "webui" / "helper" / "windows").exists()
    assert "go-winres" not in log.read_text()
    assert _build(repo, go, log, "macos").returncode == 2
    assert _build(repo, go, log, "mac").returncode == 0
    assert _mac_zip(repo).exists() and not (repo / "omnichest3d" / "webui" / "helper" / "windows").exists()


def test_an_emergency_patch_keeps_its_four_numbers_as_the_file_version(scratch):
    repo, go, log = scratch
    (repo / "helper" / "VERSION.windows").write_text("0.1.1.1")
    _commit(repo, "patch")
    result = _build(repo, go, log, "windows")
    assert result.returncode == 0, result.stderr
    assert re.search(r"--file-version 0\.1\.1\.1$", log.read_text(), re.MULTILINE)


def test_a_version_file_that_holds_no_version_stops_the_build(scratch):
    repo, go, log = scratch
    (repo / "helper" / "VERSION.linux").write_text("0.1\n")
    _commit(repo, "bad")
    result = _build(repo, go, log)
    assert result.returncode != 0
    assert "helper/VERSION.linux holds no version like 0.1.1" in result.stderr
    assert not log.exists()


def _released(repo: Path, branch: str = "0.1.4-experimental") -> None:
    """The scratch repository as a release left it: tagged v0.1.3, the
    work going on on `branch` (a detached head when empty)."""
    _git(repo, "tag", "v0.1.3")
    if branch:
        _git(repo, "checkout", "-q", "-b", branch)
    else:
        _git(repo, "checkout", "-q", "--detach")


def test_a_helper_changed_since_the_release_takes_the_branch_s_number(scratch):
    """The Windows helper changes on 0.1.4-experimental, so it is 0.1.4,
    as the tool will be; Linux, left alone, keeps its 0.1.3 and its bytes,
    and is offered to no computer."""
    repo, go, log = scratch
    _released(repo)
    assert _build(repo, go, log, "linux").returncode == 0
    linux_before = _info(repo, "linux")

    with open(repo / "helper" / "main_windows.go", "a") as f:
        f.write("// changed\n")
    _commit(repo, "windows only")
    log.unlink()
    result = _build(repo, go, log)
    assert result.returncode == 1
    assert (
        "the windows helper changed since v0.1.3, so it takes this branch's number: "
        "helper/VERSION.windows says 0.1.1, where it is 0.1.4"
    ) in result.stderr
    # Stopped before the tests and before anything was built.
    assert " vet " not in log.read_text() and " build " not in log.read_text()
    assert not (repo / "omnichest3d" / "webui" / "helper" / "windows").exists()

    (repo / "helper" / "VERSION.windows").write_text("0.1.4\n")
    bumped = _commit(repo, "windows takes 0.1.4")
    result = _build(repo, go, log)
    assert result.returncode == 0, result.stderr
    assert _info(repo, "windows")["version"] == f"0.1.4+{bumped}"
    assert _info(repo, "linux") == linux_before


def test_a_change_not_yet_committed_counts_as_a_change(scratch):
    repo, go, log = scratch
    _released(repo)
    with open(repo / "helper" / "main_linux.go", "a") as f:
        f.write("// being changed\n")
    result = _build(repo, go, log, "linux")
    assert result.returncode == 1
    assert "helper/VERSION.linux says 0.1.3, where it is 0.1.4" in result.stderr


def test_off_a_branch_a_changed_helper_is_newer_than_the_release(scratch):
    """An emergency patch is built from main, which names no next
    release: the helper's number is then at least newer than the last."""
    repo, go, log = scratch
    _released(repo, branch="")
    (repo / "helper" / "VERSION.linux").write_text("0.1.2\n")
    _commit(repo, "an older number")
    result = _build(repo, go, log, "linux")
    assert result.returncode == 1
    assert "so its number is newer than 0.1.3: helper/VERSION.linux says 0.1.2" in result.stderr

    (repo / "helper" / "VERSION.linux").write_text("0.1.3.1\n")
    patch = _commit(repo, "an emergency patch")
    result = _build(repo, go, log, "linux")
    assert result.returncode == 0, result.stderr
    assert _info(repo, "linux")["version"] == f"0.1.3.1+{patch}"


GO = Path("/usr/local/go/bin/go")


def _real_sources(platform: str) -> list[str]:
    """What the script's `sources` names for `platform`, with the real Go
    and the real helper/."""
    script = (REPO_ROOT / "scripts" / "build-helper.sh").read_text()
    function = script[script.index("sources() {") : script.index("\n}\n", script.index("sources() {")) + 3]
    result = subprocess.run(
        ["bash", "-c", f'{function}\nREPO="$1"; GO="$2"; sources "$3"', "sources", str(REPO_ROOT), str(GO), platform],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.split()


@pytest.mark.skipif(not GO.exists(), reason="Go is not installed here")
def test_the_mac_build_counts_the_files_that_call_apple_s_code():
    """`go list` puts a file with `import "C"` in CgoFiles, not GoFiles,
    so the Mac's five such files were not among what its build compiles,
    and a change to one alone moved nothing."""
    mac = _real_sources("darwin")
    for name in ("login_darwin.go", "netfs_darwin.go", "spawn_darwin.go", "tray_darwin.go", "unpack.go"):
        assert f"helper/internal/macdesk/{name}" in mac, name
    # Windows and Linux are listed with CGO off: no Mac file among theirs.
    for platform in ("windows", "linux"):
        assert not [f for f in _real_sources(platform) if "macdesk" in f], platform
