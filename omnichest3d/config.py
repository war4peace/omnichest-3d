"""Configuration loading.

docs/developer-notes.md lists the variables (`OMNICHEST_*`) and their defaults. An
OMNICHEST_* name that nothing reads stops the program rather than being ignored
(check_env_names).

No setting guards the deletion of a source archive: after a successful extraction
it is unconditional (execution/runner.py). OMNICHEST_ALLOW_SOURCE_DELETION, which
once did, is retired.
"""

from __future__ import annotations

import difflib
import functools
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from omnichest3d import spoolman
from omnichest3d.constants import (
    DEFAULT_VIEWER_CACHE_BYTES,
    DEFAULT_VIEWER_LARGE_MODEL_BYTES,
    DEFAULT_VIEWER_MAX_MODEL_BYTES,
    EXTRACTION_TIMEOUT_SECONDS,
)


class ConfigError(ValueError):
    """The environment names a setting that does not exist, or one the
    program cannot start with: a library named by no folder, or a
    database folder named without the move (appdata.database_left_behind)."""


#: What the name of every setting in the environment begins with.
ENV_PREFIX = "OMNICHEST_"
#: Every OMNICHEST_* name something in this project reads. Config.from_env
#: reads the first group; the rest are read by tools, scripts and tests,
#: and are listed so that setting one is not mistaken for a typo.
#:
#: The list exists because a misspelt name used to be ignored in silence - and every
#: default is the development machine's own mounts, so `OMNICHEST_STL_OUT=/scratch`
#: ran against the real library, where a run deletes sources. It happened once,
#: harmlessly, with `OMNICHEST_CONFIG` for `OMNICHEST_CONFIG_PATH`. The defaults
#: themselves stay until release; what changes is that an unknown name stops the
#: program.
CONFIG_ENV_VARS = frozenset(
    {
        "OMNICHEST_STL_DL_PATH",
        "OMNICHEST_STL_TMP_PATH",
        "OMNICHEST_STL_OUT_PATH",
        "OMNICHEST_CONFIG_PATH",
        "OMNICHEST_DATABASE_PATH",
        "OMNICHEST_BACKUP_PATH",
        "OMNICHEST_EXTERNAL_BACKUP_PATH",
        "OMNICHEST_LOG_LEVEL",
        "OMNICHEST_FREE_SPACE_FLOOR_GB",
        "OMNICHEST_FREE_SPACE_SAFETY_MARGIN",
        "OMNICHEST_SAVE_FULL_SIZE_PREVIEWS",
        "OMNICHEST_WEBUI_PORT",
        "OMNICHEST_SECURE_COOKIES",
        "OMNICHEST_THUMBNAIL_WORKERS",
        "OMNICHEST_EXTRACTION_TIMEOUT_SECONDS",
        "OMNICHEST_RENDER_MEMORY_PERCENT",
        "OMNICHEST_VIEWER_LARGE_MODEL_BYTES",
        "OMNICHEST_VIEWER_MAX_MODEL_BYTES",
        "OMNICHEST_VIEWER_CACHE_BYTES",
        "OMNICHEST_DOWNLOAD_PROBE_SECONDS",
        "OMNICHEST_RENDER_AFTER_RUN",
        "OMNICHEST_LOG_FILE",
        "OMNICHEST_LOG_TO_STDERR",
        "OMNICHEST_PRINT_ARCHIVE_PATHS",
        "OMNICHEST_SPOOLMAN_URL",
    }
)
OTHER_ENV_VARS = frozenset(
    {
        "OMNICHEST_E2E_PASSWORD",  # tools/fake_helper.py e2e, and the helper's live check
        "OMNICHEST_MEASURE_PASSWORD",  # tools/measure_viewer.py
        "OMNICHEST_LIVE_BASE",  # helper/internal/livecheck
        "OMNICHEST_LIVE_USER",  # helper/internal/livecheck
        "OMNICHEST_REFERENCE_DIR",  # a database kept for measurements
        "OMNICHEST_REFERENCE_LIBRARY",  # the library that database is made from
        "OMNICHEST_TEST_KILL_ON_MODEL",  # tests/unit/test_thumbnailing.py
        "OMNICHEST_TEST_KILL_SIGNAL",  # tests/unit/test_thumbnailing.py
        "OMNICHEST_TEST_HANG_MARK",  # tests/unit/test_corrupted_check.py
        "OMNICHEST_TEST_HANG_ON_MODEL",  # tests/unit/test_thumbnailing.py
        "OMNICHEST_TEST_HANG_READ_ON",  # tests/unit/test_corrupted_check.py
        "OMNICHEST_TEST_HANG_EVEN_PLAIN",  # tests/unit/test_thumbnailing.py
        "OMNICHEST_TEST_PLAIN_SECONDS",  # tests/unit/test_thumbnailing.py
        "OMNICHEST_TEST_SLOW_MODEL",  # tests/unit/test_thumbnailing.py
        "OMNICHEST_TEST_BEGUN_LOG",  # tests/unit/test_thumbnailing.py
        "OMNICHEST_TEST_HANG_WITH_PARTIAL",  # tests/unit/test_thumbnailing.py
    }
)
KNOWN_ENV_VARS = CONFIG_ENV_VARS | OTHER_ENV_VARS


def check_env_names(environ: Mapping[str, str]) -> None:
    """ConfigError for the first OMNICHEST_* name nothing reads, naming the
    closest one that is read. Names are compared by what follows the prefix:
    it is most of a short name, and with it any two names look alike."""
    unknown = sorted(name for name in environ if name.startswith(ENV_PREFIX) and name not in KNOWN_ENV_VARS)
    if not unknown:
        return
    name = unknown[0]
    known = sorted(known.removeprefix(ENV_PREFIX) for known in KNOWN_ENV_VARS)
    closest = difflib.get_close_matches(name.removeprefix(ENV_PREFIX), known, n=1, cutoff=0.6)
    hint = f" Did you mean {ENV_PREFIX}{closest[0]}?" if closest else ""
    others = f" ({len(unknown) - 1} more unknown: {', '.join(unknown[1:])})" if len(unknown) > 1 else ""
    raise ConfigError(
        f"{name} is not a setting this program reads.{hint}{others} "
        "Nothing was done: a misspelled name would otherwise be ignored, and the "
        "tool would work without the setting."
    )


#: The folders that have no default, and what each is for: a run deletes
#: from the first what it has filed, so no guess is good enough.
REQUIRED_FOLDERS = {
    "OMNICHEST_STL_DL_PATH": "the folder with the downloads",
    "OMNICHEST_STL_TMP_PATH": "a folder for unpacking archives",
}


def check_required_folders(environ: Mapping[str, str]) -> None:
    """ConfigError naming each folder of REQUIRED_FOLDERS that is not
    set."""
    missing = [name for name in REQUIRED_FOLDERS if _env_set(name, environ) is None]
    if missing:
        raise ConfigError(
            f"{' and '.join(missing)} {'is' if len(missing) == 1 else 'are'} not set. Nothing was done: set "
            + ", and ".join(f"{name} to {REQUIRED_FOLDERS[name]}" for name in missing)
            + "."
        )


def _env_set(name: str, environ: Mapping[str, str]) -> str | None:
    """The variable's value, or None when it is unset or holds only
    spaces. Empty is unset everywhere: an Unraid template passes a field
    left empty as `NAME=`, which read as the current folder for a path,
    "no" for a yes-or-no, and a traceback for a number."""
    raw = environ.get(name)
    return raw if raw is not None and raw.strip() else None


def _env_str(name: str, default: str, environ: Mapping[str, str]) -> str:
    raw = _env_set(name, environ)
    return default if raw is None else raw


def _env_required_path(name: str, environ: Mapping[str, str]) -> Path:
    """A path check_required_folders has found set."""
    return Path(environ[name])


def _config_folder(environ: Mapping[str, str]) -> Path:
    """OMNICHEST_CONFIG_PATH, or ~/.local/share/omnichest3d when it is unset.

    The home folder is asked for only then: a container runs as a user given
    by number alone (PUID and PGID), who has none, and Path.home() raises for
    that user even when the variable names the folder."""
    named = _env_optional_path("OMNICHEST_CONFIG_PATH", environ)
    if named is not None:
        return named
    try:
        home = Path.home()
    except (RuntimeError, KeyError):
        raise ConfigError(
            "OMNICHEST_CONFIG_PATH is not set, and this user has no home folder to keep the tool's data in. "
            "Nothing was done: set OMNICHEST_CONFIG_PATH to the folder for it."
        ) from None
    return home / ".local/share/omnichest3d"


def _env_optional_path(name: str, environ: Mapping[str, str]) -> Path | None:
    """A path that is genuinely optional, where unset and empty mean the
    same thing - so `OMNICHEST_LOG_FILE=` in a compose file turns it off rather
    than pointing the log at the current directory."""
    raw = environ.get(name, "").strip()
    return Path(raw) if raw else None


def _env_paths(name: str, default: str, environ: Mapping[str, str]) -> tuple[Path, ...]:
    """Several paths in one variable, separated by "|" (for
    OMNICHEST_STL_OUT_PATH; OMNICHEST_PRINT_ARCHIVE_PATHS moved from ":" to
    match).

    Not ":", which it was: a share's path can hold a colon, and an Unraid
    template field is not a shell, where PATH taught everyone the colon.
    Not a comma either, a legal and common character in a folder's name.
    A "|" in one is rare enough to give up. Blank entries are dropped, so
    a trailing "|" or an empty variable both mean "none", which is what a
    compose file that sets the key and leaves it empty is trying to say.
    The same path twice is kept once.
    """
    raw = environ.get(name, default)
    return tuple(dict.fromkeys(Path(part.strip()) for part in raw.split("|") if part.strip()))


def _env_float(name: str, default: float, environ: Mapping[str, str]) -> float:
    raw = _env_set(name, environ)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        raise ConfigError(
            f"{name} is {raw!r}, which is no number. Nothing was done: set it to a number, or leave it empty."
        ) from None


def _env_int(name: str, default: int, environ: Mapping[str, str]) -> int:
    raw = _env_set(name, environ)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        raise ConfigError(
            f"{name} is {raw!r}, which is no whole number. Nothing was done: set it to one, or leave it empty."
        ) from None


# Module-level so a test can point them at fixture files: the
# "unlimited" sentinels below are the easy thing to get wrong, and
# getting them wrong means over-provisioning workers inside a
# memory-capped container - which fails as an OOM kill, not an error.
_CGROUP_MEMORY_LIMIT_PATHS = (
    "/sys/fs/cgroup/memory.max",                      # cgroup v2
    "/sys/fs/cgroup/memory/memory.limit_in_bytes",    # cgroup v1
)


def _usable_memory_gb() -> float | None:
    """Memory this process may actually use, honouring a container limit.

    Checked before /proc/meminfo because inside Docker - which is how
    this ships - both /proc/meminfo and os.sysconf report the HOST's
    memory, not the container's. Sizing a worker pool off the host's
    64 GB when the container was given 4 GB is exactly the mistake that
    ends in the OOM killer.
    """
    limit = _cgroup_limit_gb()
    return limit if limit is not None else _host_available_gb()


def _cgroup_limit_gb() -> float | None:
    """A container's memory limit, or None where it has none."""
    for path in _CGROUP_MEMORY_LIMIT_PATHS:
        try:
            raw = Path(path).read_text().strip()
        except OSError:
            continue
        if raw == "max":
            break  # cgroup v2, explicitly unlimited
        try:
            limit = int(raw)
        except ValueError:
            continue
        # cgroup v1 signals "unlimited" with a near-2^63 sentinel rather
        # than a word, so a plausibility bound is the only way to spot it.
        if 0 < limit < (1 << 62):
            return limit / 1e9
    return None


def _host_available_gb() -> float | None:
    """The host's MemAvailable: what a new program could take without
    swapping, page cache it may reclaim included."""
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024 / 1e9
    except (OSError, ValueError, IndexError):
        pass
    return None


# What a container's processes use against its limit, and the file cache
# in it the kernel may take back, by cgroup version. Module-level, as the
# limit's paths are, so a test points them at fixture files.
_CGROUP_MEMORY_USE_PATHS = (
    ("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory.stat", "inactive_file"),  # cgroup v2
    (
        "/sys/fs/cgroup/memory/memory.usage_in_bytes",
        "/sys/fs/cgroup/memory/memory.stat",
        "total_inactive_file",
    ),  # cgroup v1
)


def _memory_free_gb() -> float | None:
    """The memory free for a new render NOW: the host's MemAvailable or,
    in a container with a memory limit, what its use leaves of the
    limit, whichever is less. Read each time it is asked, in
    microseconds: a server shares its memory with VMs and containers
    that start and stop, and a figure taken when this program started
    counts a VM started since as free. None where neither says."""
    host = _host_available_gb()
    limit = _cgroup_limit_gb()
    if limit is None:
        return host
    for use_path, stat_path, cache_key in _CGROUP_MEMORY_USE_PATHS:
        try:
            used = int(Path(use_path).read_text().strip())
            cache = 0
            for line in Path(stat_path).read_text().splitlines():
                key, _, value = line.partition(" ")
                if key == cache_key:
                    cache = int(value)
        except (OSError, ValueError):
            continue
        left = max(0.0, limit - max(0, used - cache) / 1e9)
        return left if host is None else min(left, host)
    return limit if host is None else min(limit, host)


# A container's CPU quota (`docker --cpus`), which, unlike a pinning,
# nothing in `os` reports. Module-level for the same reason as the memory
# paths above: a test points them at fixture files.
_CGROUP_CPU_QUOTA_PATHS = (
    ("/sys/fs/cgroup/cpu.max", None),  # cgroup v2: "<quota> <period>"
    ("/sys/fs/cgroup/cpu/cpu.cfs_quota_us", "/sys/fs/cgroup/cpu/cpu.cfs_period_us"),  # cgroup v1
)


def _cpu_quota() -> float | None:
    """The CPUs a container's quota allows, or None where there is none."""
    for quota_path, period_path in _CGROUP_CPU_QUOTA_PATHS:
        try:
            fields = Path(quota_path).read_text().split()
            if period_path is not None:
                fields.append(Path(period_path).read_text().strip())
        except OSError:
            continue
        # "max" (v2) and -1 (v1) are how each version says there is none.
        if len(fields) != 2 or fields[0] in ("max", "-1"):
            return None
        try:
            quota, period = int(fields[0]), int(fields[1])
        except ValueError:
            continue
        return quota / period if quota > 0 and period > 0 else None
    return None


def _usable_cpus() -> int:
    """The CPUs this process may run on: those it is pinned to, fewer
    still under a container's quota.

    Not os.cpu_count(), which counts the host's: Unraid pins a container
    with --cpuset-cpus, and pinned to 2 CPUs of this VM's 9, Python 3.14
    says os.cpu_count() 9 and os.process_cpu_count() 2. A quota is CPU
    time, not CPUs, so it is not seen by either; 2.5 CPUs of it are
    counted as 2."""
    cpus = os.process_cpu_count() or os.cpu_count() or 1
    quota = _cpu_quota()
    if quota is not None:
        cpus = min(cpus, max(1, int(quota)))
    return cpus


def _default_thumbnail_workers() -> int:
    """Bounded by physical cores and by memory, not by os.cpu_count().

    Both halves are measured:

    - The CPUs are the ones this process may use (_usable_cpus), and
      they count SMT siblings, which deliver roughly a quarter of a
      core each, not a whole one. The development VM reports nine CPUs but
      is backed by five physical cores (four contributing both threads),
      and a workload touching no memory at all still plateaued at 4.36x.
      Halving is the cheap approximation of "physical cores" - there is no
      portable way to ask, and a guest is not even told the truth: this
      VM's lscpu reports "Thread(s) per core: 1" for what are really SMT
      siblings.
    - A single 600 MB STL peaks near 1.3 GB RSS while rendering, so eight
      workers on the largest models in the real library reached 9.1 GB.
      2 GB per worker leaves the parent and the page cache room to live.
    """
    by_cpu = max(1, _usable_cpus() // 2)
    memory_gb = _usable_memory_gb()
    if memory_gb is None:
        return by_cpu
    return max(1, min(by_cpu, int(memory_gb // 2)))


#: What a byte of a TEXT STL costs to draw, in binary-STL bytes: Models'
#: 1.83 GB text statue `full-model-no-hand.stl` peaked at 2.21 GB, 1.2x
#: its size against binary's 6, so 0.2, and 0.25 with room. The extension
#: does not say which an STL is; thumbnailing._stl_equivalent_bytes reads
#: the first bytes of a big one.
TEXT_STL_WEIGHT = 0.25

#: How long the pre-check watches an incomplete source for growth - see
#: Config.download_probe_seconds for what the probe is and is not. Read
#: when each Config is built rather than frozen into the field, so the
#: test suite can shorten it: every unit test with an unfinished download
#: in it waited out the full three seconds for a probe none of them was
#: about. tests/conftest.py lowers it and pins this value.
DEFAULT_DOWNLOAD_PROBE_SECONDS = 3.0

#: Peak RSS while rendering a binary STL, over its size on disk, at the
#: backfill's 1024 px. Measured, with the drawing's VTK stages letting
#: go of their inputs: 300 MB peaked at 1.81 GB, 600 MB at 3.55 GB and
#: 1.10 GB at 6.25 GB, 6.05x to 5.66x with the interpreter's own; before
#: that cut, 7.8x to 7.2x.
#:
#: Measured on binary STLs: a TEXT STL takes 263 bytes a triangle
#: against binary's 50, so it holds far fewer triangles for its size,
#: and is weighed by TEXT_STL_WEIGHT.
_RENDER_PEAK_RSS_RATIO = 6.0
#: The same number, for the modules that turn a limit in model bytes back
#: into the memory it stands for when they describe it.
RENDER_PEAK_RSS_RATIO = _RENDER_PEAK_RSS_RATIO

#: How much of the machine's memory one render may use, as a percentage:
#: the rest is left for the server, the page cache and everything else
#: while one render holds its peak. The Settings page changes it
#: (omnichest3d/settings.py); OMNICHEST_RENDER_MEMORY_PERCENT only
#: supplies the value it starts from.
DEFAULT_RENDER_MEMORY_PERCENT = 75.0


def render_budget_bytes(percent: float, held_bytes: int = 0) -> int:
    """The memory renders may hold together at `percent`, measured now:
    of the memory free now (_memory_free_gb) and `held_bytes`, what the
    tool's own renders have taken since they began, which their end
    gives back. 0 when there is no limit - `percent` is 0, or the
    machine will not say how much memory it has."""
    free_gb = _memory_free_gb()
    if free_gb is None or percent <= 0:
        return 0
    return int((free_gb * 1e9 + max(0, held_bytes)) * min(percent, 100.0) / 100)


def max_model_bytes_for(percent: float, held_bytes: int = 0) -> int:
    """The size above which a model is refused rather than attempted,
    in binary-STL bytes, when one render may use `percent` of memory.

    Rendering a model this installation cannot hold does not fail as an
    error - the OOM killer takes the worker with SIGKILL, which once ended
    the whole backfill. Refusing it up front turns a six-day job that dies
    into one that finishes and says which models it could not do. The
    memory a model needs is its size in binary-STL bytes times the
    measured peak ratio above, so the budget is divided by that ratio.

    0 means no ceiling: when an admin turns the limit off, and when the
    machine will not say how much memory it has - a guess in that
    direction would refuse models that render perfectly well, and the
    broken-pool recovery covers the case this ceiling exists to avoid.
    """
    budget = render_budget_bytes(percent, held_bytes)
    return int(budget / _RENDER_PEAK_RSS_RATIO) if budget else 0


def _default_max_model_bytes() -> int:
    return max_model_bytes_for(DEFAULT_RENDER_MEMORY_PERCENT)


#: _RENDER_PEAK_RSS_RATIO is STL's, and it is not every format's. This
#: is what each other format costs expressed as a MULTIPLE of it, so
#: that one ceiling and one deferral threshold keep working: a model's
#: size is converted to STL-equivalent bytes before either is applied.
#:
#: Each was the format's measured multiple of its own size divided by 1.55, and is that multiple
#: divided by 6.0 since STL's ratio was measured again: the memory a format's model is estimated at
#: is what it was, and only binary STL's went up, to what it measures. Measured again on 16 models
#: the Models backfill drew, every one came in under its multiple below: OBJ at most 9.8x, FBX 59x,
#: Blender 70x, with the interpreter's own; the four 3MFs carried pictures and were not drawn.
#:
#: All three are measured, and all three are the WORST density seen rather than the average, because
#: the two errors are not symmetric. Refusing a model that would have rendered says so, names the
#: size and the limit, and can be undone by raising the share on the Settings page; attempting one
#: that will not fit ends as an OOM kill. Measured against the real cost, on a library of 1.2
#: million files, peak RSS over the interpreter's own ~400 MB:
#:
#:   obj    3.0-9.6x the file size over 55 renders     -> 7.75x, 7.75 / 6.0 ~ 1.3
#:   fbx    up to 66x over 33 renders                  -> 69.75x, / 6.0 ~ 11.7
#:   blend  up to 135x over the blend renders          -> 139.5x, / 6.0 ~ 23.3
#:
#: FBX's is that of ufbx, which reads FBX first (rendering/fbx_mesh.py): 12x and 1 GB more. All
#: 1,583 FBX of two libraries, read and drawn, peaked at 0.95 GB plus at most 9x their size - a file
#: of 503 MB at 4.4 GB. Without the library built, assimp reads them, and ASSIMP_FBX_WEIGHT is
#: FBX's.
#:
#: assimp's is 42x and 1 GB more (RENDER_FIXED_BYTES). A small file's ratio is higher, 66x, because
#: loading the reader is most of its cost. 15 FBX of 0.17 to 0.33 GB drew in 2.0 to 11.7 GB, 7 to
#: 36x their size, where 70x would have refused them all. Of 52 readable FBX of 16 to 352 MB, one
#: fresh process each at the backfill's 1024 px, every one peaked at 0.83 to 0.93 GB plus at most
#: 39x its size, and 42x leaves room over the worst.
#:
#: The big ones are not the renderer being wasteful. Peak memory follows
#: the TRIANGLES, and Blender and FBX are binary and compact, so the file
#: size predicts the triangle count badly: density ran from 5 to 99 bytes
#: per triangle. A 9.6 MB `.blend` holds 1.5 million triangles, as many as
#: a 75 MB binary STL.
#:
#: `3mf` is the one measured after its reader was changed rather than before. A 3MF with no embedded
#: thumbnail is rendered from its own geometry, which is XML inside a zip: the reader used to hold
#: the whole inflated document and an Element per vertex, and five real files peaked at **63.6x to
#: 89.6x their own size in the parse alone**. The reader now streams (rendering/threemf_mesh.py),
#: and the same five files render whole at 24.7-33.3x over the interpreter's own RSS: 33.3 / 1.55 ~
#: 22, rounded up to 25, 38.75x, and 38.75 / 6.0 ~ 6.5. Without the entry the table fell through to
#: 1.0 - the COMPRESSED size at face value - while the 3D viewer weighed the same format at 18x, so
#: the guard that exists to prevent an OOM kill was the one guard the format could walk past.
#:
#: The last five go the other way, and they are the reason this is a
#: table of weights and not a table of large numbers. `.skp`, `.c4d`,
#: `.max`, `.lys` and `.lyt` never read the geometry at all - they lift out an image
#: the authoring application already saved (rendering/embedded_preview
#: .py) - so the work is bounded by the preview and not by the model.
#: The worst case measured is a 1.4 GB `.max` costing 6.5 MB of peak
#: RSS over the interpreter's own, a ratio of 0.005; a hundredth is
#: twice that, and keeps a 1.4 GB file from being refused on a small
#: machine for a cost it does not have.
RENDER_SIZE_WEIGHTS = {
    "3mf": 6.5,
    "obj": 1.3,
    "fbx": 2.0,
    "blend": 23.3,
    "skp": 0.01,
    "c4d": 0.01,
    "max": 0.01,
    "lys": 0.01,
    "lyt": 0.01,
    # Fourteen formats drawn from the picture their program keeps of the
    # model (rendering/saved_pictures.py), weighed as the five above: the
    # reader takes a head, a tail, one stream or one zip entry, never the
    # geometry. Measured on each format's largest real file, one fresh
    # process each: at most 13.3 MB over the interpreter's own, a
    # `.123dx` decoding its 1024 px picture, and 0.1 MB for a 1.4 GB
    # ZBrush project.
    **dict.fromkeys(
        (
            "ztl", "zpr", "zbp", "sldprt", "sldasm", "ipt", "f3d", "123dx",
            "3dm", "mview", "form", "catpart", "fcstd", "duf",
        ),
        0.01,
    ),
    # Eleven formats read by assimp, measured as the three above were:
    # one fresh process per file at the backfill's 1024 px, 65 real
    # files, each format's largest and densest. Every draw carries about
    # 0.57 GB whatever the file, the canvas and the reader, as an STL's
    # does; above it, the worst memory per byte of each, over 6.0 and
    # rounded up: `.3ds` 50.7x (a 23 MB wall panel; the 55 MB sculpt
    # peaked highest, at 3.0 GB), `.lwo` 22.9x, `.cob` 19.7x, `.dae`
    # 14.8x, `.ply` 14.6x, `.pmx` 13.4x, `.glb` 11.9x, `.smd` 2.8x, `.x`
    # 2.4x. `.vrm` is glTF inside and `.x3d` XML as Collada is, two
    # files each, so each takes its sibling's weight rather than its own
    # two files' 0.6x and 5.1x.
    "3ds": 9.0,
    "lwo": 4.0,
    "cob": 3.5,
    "dae": 2.5,
    "ply": 2.5,
    "pmx": 2.5,
    "x3d": 2.5,
    "glb": 2.0,
    "vrm": 2.0,
    "smd": 0.5,
    "x": 0.5,
    # Four formats whose mesh is unpacked from a container
    # (rendering/container_meshes.py), measured the same way: 22 real
    # files, each format's largest and densest. The same 0.56 GB per
    # draw; above it, the worst per byte of the files of 1 MB or more,
    # over 6.0 and rounded up: `.amf` 41.3x (zipped XML, which unpacks
    # tenfold), `.thing` 39.4x, `.ags` 14.9x. `.3dxml`'s largest file is
    # 0.85 MB, at 18.1x. The heaviest peaked 0.75 GB, a 21 MB `.ags`; the
    # slowest took 7.6 s, a 12 MB `.amf`.
    "amf": 7.0,
    "thing": 7.0,
    "3dxml": 3.0,
    "ags": 2.5,
    # `.chitubox`: 36 bytes a triangle against a binary STL's 50, so a
    # byte of it is at most 50/36, or 1.39, of one of STL. Measured the
    # same way, five of them beside an STL of exactly their triangles:
    # each took a little less memory than its STL. From 500 MB to the
    # largest, 1.38 GB and 38 million triangles, a draw peaked at 6.3x to
    # 6.9x its size above the 0.56 GB, the largest at 10.1 GB, where this
    # counts 8.4x.
    "chitubox": 1.4,
    # `.factory`: binary STLs, compressed. Each of six real files, 5 KB to
    # 41 MB, was drawn beside an STL of exactly its triangles, and took as
    # much memory as its STL or up to 21 MB less. So it weighs what its
    # STLs come to: at most 3.38 times the file in those of 1 MB or more,
    # rounded up. Per byte above the 0.56 GB, as the four above were
    # measured, a 1 MB file would weigh 27: nearly all of its peak is what
    # any draw takes.
    "factory": 3.5,
    # STEP and IGES (rendering/cad_mesh.py), and RENDER_FIXED_BYTES below.
    # Their memory follows the triangles and hardly the size, so this is
    # what most files take: of 339 real ones, each drawn in a process of its
    # own, 335 took at most 0.3 GB and 10 times their size above the 0.6 GB
    # of any draw, three took up to 0.3 GB more, and one needed the lower
    # precision. The reader is stopped at the memory one render may use, so
    # a file this says too little of is read at the lower precision or
    # refused, and never takes the machine's memory.
    **dict.fromkeys(("step", "stp", "igs", "iges"), 1.7),
}


#: The memory a format's render takes whatever the file's size, on top of what RENDER_SIZE_WEIGHTS
#: counts a byte at: an FBX of 16 MB peaks at 0.93 GB, the reader and the renderer loaded, and one
#: of 154 MB at 6.82 GB through assimp. The same 1 GB for ufbx. One weight for both had to be the
#: small file's 70x, which refused the large ones at twice their cost.
RENDER_FIXED_BYTES = {
    "fbx": 1_000_000_000,
    **dict.fromkeys(("step", "stp", "igs", "iges"), 300_000_000),
}


#: FBX's weight when assimp reads it, the ufbx library not built: 42x its
#: size and RENDER_FIXED_BYTES' 1 GB.
ASSIMP_FBX_WEIGHT = 7.0

#: The two readers in C, compiled by scripts/build-readers.sh: ufbx with the
#: tool's wrapper over it, for FBX, and the text of a .3mf's mesh
#: (rendering/threemf_text.py). Build artifacts, not in git.
UFBX_LIBRARY = Path(__file__).resolve().parent / "rendering" / "ufbx" / "libomnichest_ufbx.so"
THREEMF_LIBRARY = Path(__file__).resolve().parent / "rendering" / "native" / "libomnichest_threemf.so"


@functools.cache
def ufbx_built() -> bool:
    """Whether scripts/build-readers.sh has built the FBX reader, asked once
    a process: a build reaches a running server with its restart."""
    return UFBX_LIBRARY.is_file()


def render_size_weight(ext: str) -> float:
    """How many bytes of binary STL one byte of this format costs to
    render. 1.0 for anything not measured, which leaves the size guards
    behaving exactly as they did before that format was added. FBX's is
    the reader's that will read it (ufbx_built)."""
    key = ext.lower().lstrip(".")
    if key == "fbx" and not ufbx_built():
        return ASSIMP_FBX_WEIGHT
    return RENDER_SIZE_WEIGHTS.get(key, 1.0)


def render_cost_bytes(ext: str, size_bytes: int) -> int:
    """What a model of this format and size costs to render, in binary-STL
    bytes: its size at the format's weight, and the memory the format
    takes whatever its size (RENDER_FIXED_BYTES) as the STL bytes that
    cost it. What every size guard holds against the render limit and
    the large-model threshold: the thumbnails', the 3D view's conversion
    and the corrupted check's read."""
    key = ext.lower().lstrip(".")
    fixed = RENDER_FIXED_BYTES.get(key, 0) / _RENDER_PEAK_RSS_RATIO
    return int(size_bytes * render_size_weight(key) + fixed)


#: What the 3D viewer's limits weigh a source byte at: how many bytes of
#: binary-STL mesh the browser tab holds per byte of source. Unlike
#: RENDER_SIZE_WEIGHTS above, which is about VTK's peak memory, this is
#: the size of the converted file itself. The two differ most for
#: Blender, whose render weight is 23.3 against a mesh of 11; for OBJ the
#: render weight is the smaller, 1.3 against 2. STL is absent and falls
#: through to 1.0: a binary STL is served as it stands, byte for byte, so
#: its estimate is exact.
#:
#: Each number is the WORST ratio of converted binary-STL bytes (84 + 50 x
#: triangles) to source bytes seen over a real-file sample, rounded up, so
#: the estimate is pessimistic the way a size guard should be. Measured on
#: 40 3MF, and on 35 each of OBJ, FBX and Blend.
VIEWER_SIZE_WEIGHTS = {
    "3mf": 18.0,
    "obj": 2.0,
    "fbx": 3.0,
    "blend": 11.0,
    # The worst over every file of each format in two large libraries,
    # rounded up: `.lwo` 4.53, `.3ds` 4.09, `.smd` 3.67, `.ply` 2.63,
    # `.cob` 1.74, `.glb` 1.46, `.pmx` 1.03, `.dae` 0.95, `.x` 0.13.
    # `.vrm` (0.06) and `.x3d` (0.61), two files each, take `.glb`'s and
    # `.dae`'s.
    "lwo": 5.0,
    "3ds": 4.5,
    "smd": 4.0,
    "ply": 3.0,
    "cob": 2.0,
    "glb": 1.5,
    "pmx": 1.5,
    "vrm": 1.5,
    "dae": 1.0,
    "x3d": 1.0,
    "x": 0.2,
    # The worst over every file of two large libraries, rounded up:
    # `.amf` 10.24, `.thing` 5.49, `.3dxml` 3.30, `.ags` 2.51.
    "amf": 10.5,
    "thing": 5.5,
    "3dxml": 3.5,
    "ags": 3.0,
    # 50/36, and 1.3889 the worst of every real file.
    "chitubox": 1.4,
    # 5.94, the worst of every real file, in one of 81 KB.
    "factory": 6.0,
    # STEP and IGES hold curves, which small files cut into any number of
    # triangles: 2.3 MB came to 136 MB of mesh, 59 times its size, where
    # files over 10 MB came to 6.5 times at most, but for one at 20. A
    # weight of 59 would refuse a 20 MB file for 10 MB of mesh, so this is
    # the large files', and the mesh route refuses by the size it has made.
    **dict.fromkeys(("step", "stp", "igs", "iges"), 7.0),
}


#: What a byte of a `.3mf`'s UNPACKED geometry converts to, for one
#: VIEWER_SIZE_WEIGHTS puts over the limit. How far a `.3mf` is packed varies
#: too much to judge a large one by: 18 is the worst of 40 files, and the 94
#: counted of those it refused held 0.9 to 5.1 bytes of mesh a byte. Unpacked,
#: the same 94 held 0.58 to 0.62. Smaller files go up to 0.72, with fewer
#: digits to a number.
VIEWER_UNPACKED_WEIGHTS = {"3mf": 0.65}


def viewer_size_weight(ext: str) -> float:
    """How many bytes of binary-STL mesh one byte of this format converts
    to, for the 3D viewer's tab limit. 1.0 for STL and anything not
    measured (the file is served unconverted)."""
    return VIEWER_SIZE_WEIGHTS.get(ext.lower().lstrip("."), 1.0)


def mesh_size_weight(ext: str) -> float:
    """How many bytes of binary-STL mesh one byte of this format holds:
    what a render's and a read's time limits are per MB of, the time
    growing with the triangles.

    Not render_size_weight, which is peak MEMORY: a limit taken from it
    gave a 26 MB Blend 3.4 hours and Models' 360 MB Spyro.OBJ 2 hours 40
    minutes stuck in one edge walk, then 5 hours 20 minutes more. The
    mesh formats are
    VIEWER_SIZE_WEIGHTS, the mesh a byte converts to; STL and anything
    unmeasured are 1.0, and the formats drawn from the picture they
    carry keep render_size_weight's hundredth, their work bounded by the
    picture."""
    key = ext.lower().lstrip(".")
    if key in VIEWER_SIZE_WEIGHTS:
        return VIEWER_SIZE_WEIGHTS[key]
    return min(1.0, render_size_weight(key))


def _env_spoolman_url(environ: Mapping[str, str]) -> str:
    """OMNICHEST_SPOOLMAN_URL as the Settings page would store it; unset or
    empty is no Spoolman. One the page would refuse stops the program, as
    a number that is not one does."""
    raw = _env_str("OMNICHEST_SPOOLMAN_URL", "", environ)
    try:
        return spoolman.normalize_url(raw)
    except ValueError as exc:
        raise ConfigError(
            f"OMNICHEST_SPOOLMAN_URL is {raw!r}, which is no address: {exc}. Nothing was done: set it to the "
            "address Spoolman opens at in a browser, or leave it empty."
        ) from None


def _env_bool(name: str, default: bool, environ: Mapping[str, str]) -> bool:
    raw = _env_set(name, environ)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


#: The folder beside the database its copies go into when
#: OMNICHEST_BACKUP_PATH is unset (Config.backup_path). appdata.BACKUPS_FOLDER
#: is this name; it lives here because appdata imports this module.
BACKUPS_FOLDER_NAME = "backups"


@dataclass(frozen=True)
class Config:
    stl_dl_path: Path
    stl_tmp_path: Path
    #: The first library OMNICHEST_STL_OUT_PATH names, the default library's
    #: starting value; None when it names none, as a fresh container's image
    #: sets it: its libraries are added on the Libraries page.
    stl_out_path: Path | None
    config_path: Path
    log_level: str
    free_space_floor_gb: float
    free_space_safety_margin: float
    # Phase 5: "save full-size previews alongside STLs in the library"
    # setting (architecture.md, "Where the pictures are") - default ON.
    save_full_size_previews: bool = True
    # The default port of the tool. Host is hardcoded 0.0.0.0 (container listens
    # on all interfaces) - only the port is a template-configurable field.
    webui_port: int = 9791
    # OFF by default, and that default is the decision rather than an
    # oversight: architecture.md's "HTTP only" makes this a home-LAN
    # tool, and turning this on with no TLS in front breaks the WebUI
    # outright. Measured rather than assumed
    # (tests/unit/test_webui_cookies.py): a client keeps a `Secure`
    # cookie handed to it over http:// and then withholds it on every
    # subsequent request, so the CSRF double-submit cookie never comes
    # back and the FIRST form POST - setup or login - is a 403, while
    # anything needing a session redirects to /login. Turn this on ONLY
    # behind a TLS-terminating reverse proxy. webui/app.py logs a
    # warning at startup, because neither of those responses says why.
    secure_cookies: bool = False
    # The thumbnail backfill renders in a pool of worker PROCESSES. See
    # _default_thumbnail_workers for why the real default is not
    # os.cpu_count() - from_env computes it from the machine, and that
    # is the path production always takes.
    #
    # The FIELD default is deliberately 1, not that computed value:
    # constructing a Config by hand is something only tests do, and a
    # hand-built Config should render in-process, where a monkeypatch
    # can reach it and a failure surfaces as itself rather than through
    # a subprocess. A test that wants the parallel path asks for it.
    thumbnail_workers: int = 1
    # Whether every render goes to a worker process, a pool of one where
    # thumbnail_workers is 1. from_env says True, so an installation of
    # one worker renders under the time limit and an OOM kill costs one
    # model, not the server. The field default is False for the reason
    # thumbnail_workers' is 1: a hand-built Config is a test's, and
    # renders in-process.
    render_in_workers: bool = False
    # The FLOOR for one archive-tool call, not the whole budget -
    # execution/archive_tools.effective_timeout_seconds raises it for a
    # unit whose expected output needs longer. Exposed because the right
    # floor depends on the storage, and the failure it prevents (a
    # genuinely hung tool holding a run open) is one only the operator
    # can judge the patience for.
    extraction_timeout_seconds: int = EXTRACTION_TIMEOUT_SECONDS
    # The model size, in binary-STL bytes, the thumbnail backfill refuses
    # outright, with TOO_LARGE naming the size and the limit; a model
    # under it waits for the memory it needs beside the others, in its
    # turn. Ask model_limit(), never the field: from_env sets
    # measure_memory, and the limit is render_memory_percent of the
    # memory free when it is asked, the Settings page's saved percent
    # replacing the variable's (omnichest3d/settings.py). max_model_bytes
    # is the fixed limit of a Config built by hand, as every test's is; 0
    # means no ceiling.
    max_model_bytes: int = 0
    render_memory_percent: float = DEFAULT_RENDER_MEMORY_PERCENT
    measure_memory: bool = False
    # The 3D viewer's limits, in bytes of binary-STL mesh.
    # viewer_large_model_bytes: the viewer says loading will take a while.
    # viewer_max_model_bytes: it refuses and offers the download instead. 0
    # turns either off.
    viewer_large_model_bytes: int = DEFAULT_VIEWER_LARGE_MODEL_BYTES
    viewer_max_model_bytes: int = DEFAULT_VIEWER_MAX_MODEL_BYTES
    # The 3D viewer's converted-mesh cache size (webui/mesh_cache.py), in
    # bytes of binary STL on the appdata volume. 0 turns the cap off.
    viewer_cache_bytes: int = DEFAULT_VIEWER_CACHE_BYTES
    # How long the pre-check watches a source it has already decided is
    # incomplete, to see whether anything is still writing to it.
    #
    # This is NOT a settle window, and the difference is the whole
    # design: it never decides whether a file is safe to process - the
    # file's own end marker does that (planning/completeness.py) - it
    # only chooses between two messages for a unit that is being skipped
    # either way. A settle window was proposed and rejected because
    # Telegram holds a queued download unchanged for 30+ minutes, so no
    # window short enough to be useful is safe.
    #
    # Paid once per pre-check, not per unit, and only when something is
    # actually suspect: a clean backlog never sleeps at all. 0 turns the
    # probe off, and everything incomplete simply reports as incomplete.
    # A value saved on the Settings page replaces it when the pre-check
    # starts (settings.py).
    download_probe_seconds: float = field(default_factory=lambda: DEFAULT_DOWNLOAD_PROBE_SECONDS)
    # A run files its units and stops; rendering their thumbnails is a
    # second button that is easily forgotten, and leaves models in the
    # library with no thumbnail and no recorded failure. On by default.
    #
    # It chains rather than renders: a run should finish when its files
    # are filed, and at target scale rendering one batch is hours. The
    # WebUI hands the work to the thumbnail slot, which has always been
    # independent of the pipeline slot; the CLI only says what is
    # pending, since it has nowhere to hand it to. A value saved on the
    # Settings page replaces it when the run finishes (settings.py).
    render_after_run: bool = True
    # Where `serve` writes its log, or None for stderr - which is the
    # default, and the right one for the container this ships as, where
    # the runtime collects stdout and a file inside the container is a
    # file nobody reads.
    #
    # Setting it means the file REPLACES stderr rather than joining it
    # (see logging_setup.py): with both, a server still launched with a
    # shell redirect writes every line twice, once into a rotating file
    # and once into an unrotated one, and nothing is bounded. Only
    # `serve` uses it - one process owns the file, so a CLI command in a
    # terminal cannot rotate the server's log out from under it.
    log_file: Path | None = None
    # The log on the console too, beside the file: what a container's
    # image sets, so Docker's log holds every line as well as the file
    # the Logs page reads. Off elsewhere: the development VM's service
    # sends the console to an unrotated file.
    log_to_stderr: bool = False
    # Where the print archive lives (architecture.md,
    # "The print archive"). Several roots, "|"-separated.
    #
    # EMPTY MEANS `stl_out`, not "nowhere" - see print_archive_roots
    # below, which is what every caller actually reads. Set this only
    # when the archive lives somewhere else.
    #
    # These roots are read and never written. The real ones are mounted
    # read-only, and the component is built on that being true.
    print_archive_paths: tuple[Path, ...] = ()
    # The libraries after the first, when OMNICHEST_STL_OUT_PATH names
    # several. The first stays in stl_out_path, which is what every hand-built
    # Config sets and what the default library starts as; library_paths is the
    # whole list.
    other_library_paths: tuple[Path, ...] = ()
    # Where the two database files live, and where their copies go. Unset
    # means the config folder, and its `backups/`, where they always were:
    # read them through database_path and backup_path below, which fall back,
    # so a Config built with only config_path - every test's, and
    # `replace(config, config_path=...)` - keeps the files with it.
    database_folder: Path | None = None
    backup_folder: Path | None = None
    # A second place for the copies, off the server's disk - a share. None,
    # the default, is no external folder: nothing is offered and nothing is
    # copied there. Never made by the tool, and checked before every copy
    # (database_copies.external_state).
    external_backup_folder: Path | None = None
    # The household's Spoolman, which the Filament Manager reads: its
    # address, as spoolman.normalize_url keeps it, or "" for none. Admin
    # → Settings overrides it (settings.SPOOLMAN_URL).
    spoolman_url: str = ""

    @property
    def database_path(self) -> Path:
        """The folder holding `omnichest3d.db` and `thumbnails.db`: the one
        every `library_db.connect` opens. The config folder unless
        OMNICHEST_DATABASE_PATH names another. It must be local storage, as
        appdata always had to be: WAL cannot lock over a network share, and
        `connect` says so when it cannot switch."""
        return self.database_folder or self.config_path

    @property
    def backup_path(self) -> Path:
        """The folder the database's copies go into: `backups/` beside the
        database unless OMNICHEST_BACKUP_PATH names another. Unlike the
        database it may be a share, since a copy is one file written once. A
        folder named here may hold other things, so only the tool's own copies
        are ever removed from it (appdata.py)."""
        return self.backup_folder or self.database_path / BACKUPS_FOLDER_NAME

    @property
    def backup_folder_is_ours(self) -> bool:
        """Whether the copies go into the default `backups/`, which holds
        only copies and is pruned by its own rule, or into a folder the
        admin named, where only the tool's own copies are touched."""
        return self.backup_folder is None

    def model_limit(self, held_bytes: int = 0) -> int:
        """The largest model one render may draw now, in binary-STL bytes;
        0 is no limit. Measured each time it is asked, from the memory
        free now and `held_bytes`, what this tool's own renders have taken
        since they began (render_budget_bytes); a Config built by hand
        keeps the fixed max_model_bytes it was given."""
        if not self.measure_memory:
            return self.max_model_bytes
        return max_model_bytes_for(self.render_memory_percent, held_bytes)

    @property
    def library_paths(self) -> tuple[Path, ...]:
        """Every configured library, the first first. What the database
        knows them by is omnichest3d/library_folders.py's, which sync()
        keeps in step with this."""
        first = () if self.stl_out_path is None else (self.stl_out_path,)
        return tuple(dict.fromkeys((*first, *self.other_library_paths)))

    @property
    def print_archive_roots(self) -> tuple[Path, ...]:
        """The folders the print-archive scan actually walks.

        **Unset means the library itself**. Plenty of people keep a
        pack's `.gcode` in the pack, beside the STL it came from - not
        ideal, and much easier from where they are standing - and a
        feature that silently ignores those files because a second
        variable was never set is a feature that looks broken. Measured
        on a library of 1.2 million files: 4,320 `.gcode` files, and
        **4,317 of them sit inside a pack**, which is the strongest link
        to a library model there is (execution/print_archive.py's
        linking) and needs no name matching at all.

        Naming `stl_out` here explicitly is therefore supported rather
        than merely tolerated: it is the default spelled out. A root
        that overlaps another - `stl_out` beside a folder inside it - is
        also fine, because the walk de-duplicates what it finds.

        The cost of the default is one directory walk of the library,
        which reconcile already does routinely; the reads that follow
        are bounded by how many `.gcode` files are actually there.
        """
        return self.print_archive_paths or self.library_paths

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Config":
        """The configuration the environment describes. `environ` is
        os.environ unless a test passes its own, so no test has to touch
        the process environment. Raises ConfigError, before reading
        anything, if an OMNICHEST_* name is one nothing reads."""
        env = os.environ if environ is None else environ
        check_env_names(env)
        check_required_folders(env)
        # The share of memory one render may use: the value the Settings
        # page starts from, and the whole answer until somebody saves one
        # there (omnichest3d/settings.py - the page wins).
        render_memory_percent = min(
            100.0, max(0.0, _env_float("OMNICHEST_RENDER_MEMORY_PERCENT", DEFAULT_RENDER_MEMORY_PERCENT, env))
        )
        # Unset or empty names no library, and the Libraries page adds
        # them. A library the variable stops naming is set aside, its packs
        # kept, never read as a library emptied.
        libraries = _env_paths("OMNICHEST_STL_OUT_PATH", "", env)
        return cls(
            stl_dl_path=_env_required_path("OMNICHEST_STL_DL_PATH", env),
            stl_tmp_path=_env_required_path("OMNICHEST_STL_TMP_PATH", env),
            stl_out_path=libraries[0] if libraries else None,
            other_library_paths=libraries[1:],
            # Deliberately NOT under stl_dl/stl_tmp/stl_out: production keeps
            # a dedicated appdata volume separate from content (see
            # "The folders" in architecture.md); this dev-time
            # default mirrors that by living outside all three content mounts.
            config_path=_config_folder(env),
            # Unset or empty: the config folder, and its backups/. Empty is
            # unset, as for OMNICHEST_LOG_FILE, so a template's empty field
            # never points the database at the current folder.
            database_folder=_env_optional_path("OMNICHEST_DATABASE_PATH", env),
            backup_folder=_env_optional_path("OMNICHEST_BACKUP_PATH", env),
            # Unset or empty: none, which the template's empty field means.
            external_backup_folder=_env_optional_path("OMNICHEST_EXTERNAL_BACKUP_PATH", env),
            log_level=_env_str("OMNICHEST_LOG_LEVEL", "INFO", env),
            free_space_floor_gb=_env_float("OMNICHEST_FREE_SPACE_FLOOR_GB", 50.0, env),
            free_space_safety_margin=_env_float("OMNICHEST_FREE_SPACE_SAFETY_MARGIN", 1.15, env),
            save_full_size_previews=_env_bool("OMNICHEST_SAVE_FULL_SIZE_PREVIEWS", True, env),
            webui_port=_env_int("OMNICHEST_WEBUI_PORT", 9791, env),
            secure_cookies=_env_bool("OMNICHEST_SECURE_COOKIES", False, env),
            thumbnail_workers=max(1, _env_int("OMNICHEST_THUMBNAIL_WORKERS", _default_thumbnail_workers(), env)),
            render_in_workers=True,
            extraction_timeout_seconds=max(
                1, _env_int("OMNICHEST_EXTRACTION_TIMEOUT_SECONDS", EXTRACTION_TIMEOUT_SECONDS, env)
            ),
            render_memory_percent=render_memory_percent,
            measure_memory=True,
            viewer_large_model_bytes=max(
                0, _env_int("OMNICHEST_VIEWER_LARGE_MODEL_BYTES", DEFAULT_VIEWER_LARGE_MODEL_BYTES, env)
            ),
            viewer_max_model_bytes=max(
                0, _env_int("OMNICHEST_VIEWER_MAX_MODEL_BYTES", DEFAULT_VIEWER_MAX_MODEL_BYTES, env)
            ),
            viewer_cache_bytes=max(0, _env_int("OMNICHEST_VIEWER_CACHE_BYTES", DEFAULT_VIEWER_CACHE_BYTES, env)),
            download_probe_seconds=max(
                0.0, _env_float("OMNICHEST_DOWNLOAD_PROBE_SECONDS", DEFAULT_DOWNLOAD_PROBE_SECONDS, env)
            ),
            render_after_run=_env_bool("OMNICHEST_RENDER_AFTER_RUN", True, env),
            log_file=_env_optional_path("OMNICHEST_LOG_FILE", env),
            log_to_stderr=_env_bool("OMNICHEST_LOG_TO_STDERR", False, env),
            print_archive_paths=_env_paths("OMNICHEST_PRINT_ARCHIVE_PATHS", "", env),
            spoolman_url=_env_spoolman_url(env),
        )
