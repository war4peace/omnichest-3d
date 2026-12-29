"""scripts/build-image.sh builds the image with all three helpers, or
without the Mac's, or without any. The script is the real one, in a
repository of its own, with stand-ins for Docker and for the helpers'
build."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "build-image.sh"

#: Says what it was asked for, and what the context holds.
DOCKER = """#!/usr/bin/env bash
echo "docker $*" >> "$LOG"
for context in "$@"; do :; done
if [ "$1" = build ]; then echo "holds $(ls "$context/omnichest3d/webui/helper" | xargs)" >> "$LOG"; fi
"""
BUILD_HELPER = """#!/usr/bin/env bash
echo "helper $1" >> "$LOG"
"""


def _program(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


@pytest.fixture
def build(tmp_path):
    """Runs the script on `branch`, or at the release `tag`, and returns (its
    result, what it did). The pages show `VERSION`."""
    repo, log = tmp_path / "repo", tmp_path / "log"
    _program(repo / "scripts" / "build-helper.sh", BUILD_HELPER)
    _program(tmp_path / "bin" / "docker", DOCKER)
    shutil.copy2(SCRIPT, repo / "scripts" / SCRIPT.name)
    (repo / ".gitignore").write_text("omnichest3d/webui/helper/\n")
    # What earlier builds left here, the Mac's too.
    for platform in ("windows", "linux", "darwin"):
        (repo / "omnichest3d" / "webui" / "helper" / platform).mkdir(parents=True)

    (repo / "omnichest3d" / "version.py").write_text('"""The version."""\n\nVERSION = "0.2.0.dev0"\n')

    def git(*args):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args],
            cwd=repo, check=True, capture_output=True,
        )

    git("init", "-q", "-b", "my-change")
    git("add", "-A")
    git("commit", "-q", "-m", "all")

    def run(*options, branch="my-change", tag=None):
        git("checkout", "-q", "-B", branch)
        if tag:
            git("tag", "-f", tag)
        log.write_text("")
        env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "LOG": str(log)}
        env = {name: value for name, value in env.items() if not name.startswith("IMAGE_")}
        done = subprocess.run(
            [repo / "scripts" / SCRIPT.name, *options], env=env, capture_output=True, text=True, timeout=60
        )
        return done, log.read_text().splitlines()

    return run


@pytest.mark.parametrize(
    "options, built, holds",
    [
        ((), ["helper all"], "windows linux darwin"),
        (("--without-mac",), ["helper windows", "helper linux"], "windows linux"),
        (("--without-helpers",), [], ""),
    ],
)
def test_the_image_holds_the_helpers_asked_for_and_no_other(build, options, built, holds):
    done, did = build(*options)

    assert done.returncode == 0, done.stderr
    assert [line for line in did if line.startswith("helper ")] == built
    builds = [line for line in did if line.startswith("docker build ")]
    assert len(builds) == 2  # the tests, then the image
    assert all(f"--build-arg HELPERS={holds} " in line for line in builds)
    held = {tuple(sorted(line.split()[1:])) for line in did if line.startswith("holds")}
    assert held == {tuple(sorted(holds.split()))}


def test_any_branch_builds_a_local_image_and_the_projects_own_keeps_its_number(build):
    _, mine = build("--without-helpers")
    _, ours = build("--without-helpers", branch="0.2.0-experimental")

    assert "--tag omnichest-3d:local " in mine[-2]
    assert "--tag omnichest-3d:0.2.0-experimental " in ours[-2]


def test_an_image_whose_number_its_pages_would_not_show_is_refused(build):
    for asked in ({"branch": "0.2.1-experimental"}, {"branch": "main", "tag": "v0.2.0"}):
        done, did = build("--without-helpers", **asked)

        assert done.returncode == 1 and did == []
        assert "its pages would show 0.2.0-experimental: correct omnichest3d/version.py" in done.stderr


@pytest.mark.parametrize("options", [("--without-mac", "--push"), ("--push", "--without-helpers")])
def test_an_image_without_a_helper_is_never_pushed(build, options):
    done, did = build(*options, branch="0.2.0-experimental")

    assert done.returncode == 2 and did == []
    assert "an image that is pushed holds all three helpers" in done.stderr


def test_an_option_it_does_not_know_builds_nothing(build):
    done, did = build("--without-linux")

    assert done.returncode == 2 and did == []
    assert "usage: scripts/build-image.sh [--without-mac | --without-helpers] [--push]" in done.stderr
