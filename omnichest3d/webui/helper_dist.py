"""The built helpers this server offers for download, one each for Windows,
Linux and a Mac (architecture.md, "The helper").

`scripts/build-helper.sh` builds `helper/` for each platform - Windows' and
Linux' here, the Mac's on the test Mac, an app in a zip - and writes the
program, a small `helper.json` and the licences of the code compiled into it
(`THIRD-PARTY-NOTICES.txt`) beside it, in a folder of the platform's own, inside
the package so they travel with the code they match. None is in the repository:
a checkout that has never built a helper simply has none to offer, and My
computers says so instead of showing a download that cannot work.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

WINDOWS = "windows"
LINUX = "linux"
#: A Mac, by the name Go and the helper give it.
DARWIN = "darwin"
#: Every platform a helper is built for, in the order the Computers page offers
#: them to a browser that is on none of them.
PLATFORMS = (WINDOWS, LINUX, DARWIN)

#: Where the build script writes - HELPER_DIR/<platform>/ - and what it
#: calls each program. The name is what the browser saves, so it is the
#: one the instructions and the helper's own installer use.
HELPER_DIR = Path(__file__).resolve().parent / "helper"
PROGRAM_NAMES = {
    WINDOWS: "OmniChest3D-Helper.exe",
    LINUX: "OmniChest3D-Helper",
    # The app, OmniChest 3D Helper.app, zipped: Safari unpacks it.
    DARWIN: "OmniChest3D-Helper-Mac.zip",
}
PROGRAM_NAME = PROGRAM_NAMES[WINDOWS]
INFO_NAME = "helper.json"
#: The licences of the code compiled into the program, each of which asks
#: that its notice go with a copy handed on (scripts/helper-notices.sh).
NOTICES_NAME = "THIRD-PARTY-NOTICES.txt"

#: What each platform's page section calls it.
PLATFORM_LABELS = {WINDOWS: "Windows", LINUX: "Linux", DARWIN: "Mac"}


@dataclass(frozen=True)
class Shipped:
    """One built helper this server has, ready to hand out."""

    platform: str
    path: Path
    version: str
    size_bytes: int
    sha256: str
    built_at: str
    #: Its licences, when the build wrote them; an old build has none.
    notices: Path | None = None

    @property
    def size_mb(self) -> float:
        return self.size_bytes / 1e6

    @property
    def file_name(self) -> str:
        return PROGRAM_NAMES[self.platform]

    @property
    def label(self) -> str:
        return PLATFORM_LABELS[self.platform]

    @property
    def media_type(self) -> str:
        """A zip as a zip, which Safari unpacks by itself: the Mac's app.
        A program as bytes."""
        return "application/zip" if self.file_name.endswith(".zip") else "application/octet-stream"


def platform_of(name: str | None) -> str:
    """A platform a helper named, as one this server builds for. A helper
    that names none, every Windows build from before Linux had one, is
    a Windows one."""
    name = (name or "").strip().lower()
    return name if name in (LINUX, DARWIN) else WINDOWS


#: "OmniChest3D-Helper/0.1.3+abc1234 (linux)": the platform a helper
#: names in its User-Agent.
_HELPER_AGENT = re.compile(r"^OmniChest3D-Helper/\S+\s+\((?P<platform>[a-z0-9]+)\)")


def helper_platform(user_agent: str | None) -> str:
    """The platform of the helper that sent `user_agent`."""
    match = _HELPER_AGENT.match(user_agent or "")
    return platform_of(match.group("platform") if match else None)


def browser_platform(user_agent: str | None) -> str:
    """The platform a browser says it runs on, for which download My
    computers offers first: a Mac for a browser saying *Macintosh*, as
    Safari, Chrome and Firefox on a Mac all do, Apple Silicon or Intel
    alike; Linux for a Linux desktop's browser (not an Android one, which
    says Linux too); Windows otherwise."""
    agent = user_agent or ""
    if "Macintosh" in agent:
        return DARWIN
    return LINUX if "Linux" in agent and "Android" not in agent else WINDOWS


#: A part of a version the helper's installer reads as a number
#: (`strconv.Atoi` in helper/internal/install): digits, signed or not.
_NUMBER = re.compile(r"^[+-]?\d+$")


def _without_build(version: str) -> str:
    return version.split("+", 1)[0]


def _version_parts(version: str) -> list[int]:
    parts = []
    for part in version.split("."):
        part = part.strip()
        if not _NUMBER.match(part):
            break
        parts.append(int(part))
    return parts


def compare_versions(a: str, b: str) -> int:
    """-1, 0 or 1 as version `a` is older than, as old as, or newer than
    `b`, by the helper installer's own rule (`compareVersions` in
    helper/internal/install/install.go): the "+build" part left out, the
    numbers compared one by one, a missing one as 0, and the text only
    when the numbers are equal. The commit hash says nothing about which
    build is newer."""
    a, b = _without_build(a), _without_build(b)
    a_parts, b_parts = _version_parts(a), _version_parts(b)
    for i in range(max(len(a_parts), len(b_parts))):
        x = a_parts[i] if i < len(a_parts) else 0
        y = b_parts[i] if i < len(b_parts) else 0
        if x != y:
            return 1 if x > y else -1
    return (a > b) - (a < b)


def _moment(value: str) -> datetime | None:
    try:
        moment = datetime.fromisoformat(value.strip())
    except (AttributeError, ValueError):
        return None
    return moment if moment.tzinfo is not None else None


def is_older(version: str, built_at: str, offered: Shipped) -> bool:
    """Whether a helper that says it runs `version`, built at `built_at`,
    is older than `offered`. The installer's rule (`newer` in
    helper/internal/install): the number decides; at one number, the
    later build time, when both are known. A helper that sends no build
    time, as an old one does, is older at the same number when it is
    another build. Nothing reported is nothing to compare."""
    if not version:
        return False
    by = compare_versions(offered.version, version)
    if by != 0:
        return by > 0
    if version == offered.version:
        return False
    mine, theirs = _moment(built_at), _moment(offered.built_at)
    if mine is not None and theirs is not None:
        return theirs > mine
    return True


def _read(directory: Path, platform: str) -> Shipped | None:
    program = directory / PROGRAM_NAMES[platform]
    info_path = directory / INFO_NAME
    try:
        size = program.stat().st_size
        info = json.loads(info_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning("the built %s helper could not be read: %s", platform, exc)
        return None
    version = str(info.get("version", "")).strip()
    if not version:
        logger.warning("%s names no version; not offering the %s helper", info_path, platform)
        return None
    return Shipped(
        platform=platform,
        path=program,
        version=version,
        size_bytes=size,
        sha256=str(info.get("sha256", "")),
        built_at=str(info.get("built_at", "")),
        notices=directory / NOTICES_NAME if (directory / NOTICES_NAME).is_file() else None,
    )


def shipped(platform: str = WINDOWS, directory: Path | None = None) -> Shipped | None:
    """The helper built for `platform`, or None when this server has none.
    A Windows build in the folder itself, where the build script wrote it
    before Linux had one, is still the Windows helper: a server that has
    not built again since serves it as it is."""
    directory = directory or HELPER_DIR
    platform = platform_of(platform)
    found = _read(directory / platform, platform)
    if found is None and platform == WINDOWS:
        found = _read(directory, WINDOWS)
    return found


def all_shipped(first: str = WINDOWS, directory: Path | None = None) -> list[Shipped]:
    """Every helper this server has built, `first`'s platform first."""
    order = [platform_of(first), *(p for p in PLATFORMS if p != platform_of(first))]
    return [found for found in (shipped(p, directory) for p in order) if found is not None]
