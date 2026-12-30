"""Config's worker-sizing logic, and its refusal of an OMNICHEST_* name
nothing reads.

Not every field is covered: most of Config is a straight read of an env
var with a literal default, where a test would restate the source. The
sizing branches, reads the filesystem, and gets the answer wrong in a
way that shows up as an OOM kill rather than an error - see
_default_thumbnail_workers. The name check is here because a misspelt
name used to fall back to a default that is the real library.
"""

import dataclasses
import os
import re
from pathlib import Path

import pytest

from omnichest3d import config as config_mod
from omnichest3d.config import (
    Config,
    ConfigError,
    _default_max_model_bytes,
    _default_thumbnail_workers,
    _usable_memory_gb,
)
from omnichest3d.constants import (
    DEFAULT_VIEWER_CACHE_BYTES,
    DEFAULT_VIEWER_LARGE_MODEL_BYTES,
    DEFAULT_VIEWER_MAX_MODEL_BYTES,
    EXTRACTION_TIMEOUT_SECONDS,
)

#: The two folders that must be set, for an environment a test writes
#: itself.
FOLDERS = {"OMNICHEST_STL_DL_PATH": "/scratch/dl", "OMNICHEST_STL_TMP_PATH": "/scratch/tmp"}

def test_thumbnail_workers_env_var_overrides_the_computed_default(monkeypatch):
    monkeypatch.setenv("OMNICHEST_THUMBNAIL_WORKERS", "7")
    assert Config.from_env().thumbnail_workers == 7


def test_thumbnail_workers_is_floored_at_one(monkeypatch):
    """A pool of zero would render nothing at all, silently."""
    monkeypatch.setenv("OMNICHEST_THUMBNAIL_WORKERS", "0")
    assert Config.from_env().thumbnail_workers == 1


def test_worker_default_is_capped_by_memory_not_just_cores(monkeypatch):
    """A 600 MB STL peaks near 1.3 GB RSS, so cores are the wrong thing
    to size by on a memory-starved box."""
    monkeypatch.setattr(config_mod.os, "process_cpu_count", lambda: 32)
    monkeypatch.setattr(config_mod, "_usable_memory_gb", lambda: 3.0)
    assert _default_thumbnail_workers() == 1  # 3 GB // 2, not 32 // 2


def test_worker_default_falls_back_to_cores_when_memory_is_unknowable(monkeypatch):
    monkeypatch.setattr(config_mod.os, "process_cpu_count", lambda: 8)
    monkeypatch.setattr(config_mod, "_usable_memory_gb", lambda: None)
    assert _default_thumbnail_workers() == 4  # half of cpu_count: SMT siblings


def test_worker_default_halves_cpu_count_for_smt(monkeypatch):
    """cpu_count counts SMT siblings, which deliver roughly a quarter of
    a core each. The dev VM reports 9 CPUs on 5 physical cores."""
    monkeypatch.setattr(config_mod.os, "process_cpu_count", lambda: 9)
    monkeypatch.setattr(config_mod, "_usable_memory_gb", lambda: 64.0)
    assert _default_thumbnail_workers() == 4


def test_worker_default_counts_only_the_cpus_it_is_pinned_to():
    """Unraid pins a container with --cpuset-cpus, and os.cpu_count()
    counts the host's CPUs whatever the pinning: 16 workers on 4 pinned
    cores of a 32-thread server. Pinned for real, in a process of its
    own, so the pinning is the kernel's."""
    import subprocess
    import sys

    if len(os.sched_getaffinity(0)) < 2:
        pytest.skip("needs two CPUs to pin to")
    two = sorted(os.sched_getaffinity(0))[:2]
    code = (
        f"import os; os.sched_setaffinity(0, {set(two)!r}); "
        "from omnichest3d import config; "
        "print(config._usable_cpus(), config._default_thumbnail_workers())"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.split()
    assert out[0] == "2"
    assert out[1] == "1"  # 2 // 2, where the host's count said more


@pytest.mark.parametrize(
    ("files", "cpus"),
    [
        ({"cpu.max": "200000 100000\n"}, 2),  # docker --cpus=2, cgroup v2
        ({"cpu.max": "250000 100000\n"}, 2),  # 2.5 CPUs of time: 2 whole ones
        ({"cpu.max": "50000 100000\n"}, 1),  # half a CPU is still one
        ({"cpu.max": "max 100000\n"}, None),  # v2: no quota
        ({"cpu.cfs_quota_us": "300000\n", "cpu.cfs_period_us": "100000\n"}, 3),  # cgroup v1
        ({"cpu.cfs_quota_us": "-1\n", "cpu.cfs_period_us": "100000\n"}, None),  # v1: no quota
    ],
)
def test_a_containers_cpu_quota_bounds_the_cpus(tmp_path, monkeypatch, files, cpus):
    """A quota (docker --cpus) is CPU time, which no os call reports."""
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    monkeypatch.setattr(
        config_mod,
        "_CGROUP_CPU_QUOTA_PATHS",
        ((str(tmp_path / "cpu.max"), None), (str(tmp_path / "cpu.cfs_quota_us"), str(tmp_path / "cpu.cfs_period_us"))),
    )
    monkeypatch.setattr(config_mod.os, "process_cpu_count", lambda: 32)
    assert config_mod._usable_cpus() == (32 if cpus is None else cpus)


def test_missing_cpu_quota_files_are_not_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "_CGROUP_CPU_QUOTA_PATHS", ((str(tmp_path / "nope"), None),))
    assert config_mod._cpu_quota() is None


def test_an_installation_renders_in_workers_and_a_hand_built_config_does_not():
    """from_env's renders all go to worker processes, under the time
    limit, even with one worker; a hand-built Config, a test's, renders
    in-process where a monkeypatch reaches."""
    assert Config.from_env(environ={**FOLDERS, "OMNICHEST_STL_OUT_PATH": "/scratch/stl_out"}).render_in_workers is True
    assert Config.__dataclass_fields__["render_in_workers"].default is False


def test_container_memory_limit_wins_over_host_memory(tmp_path, monkeypatch):
    """Inside Docker - how this ships - /proc/meminfo reports the HOST's
    memory. Sizing off that in a 4 GB container is the OOM-kill bug."""
    limit = tmp_path / "memory.max"
    limit.write_text("4294967296\n")  # 4 GiB
    monkeypatch.setattr(config_mod, "_CGROUP_MEMORY_LIMIT_PATHS", (str(limit),))
    assert _usable_memory_gb() == 4294967296 / 1e9


def test_cgroup_v2_unlimited_sentinel_falls_through_to_the_host(tmp_path, monkeypatch):
    limit = tmp_path / "memory.max"
    limit.write_text("max\n")
    monkeypatch.setattr(config_mod, "_CGROUP_MEMORY_LIMIT_PATHS", (str(limit),))
    # Falls through to /proc/meminfo, which on any real machine is a
    # positive number - the point is that "max" is not read as a limit.
    assert (_usable_memory_gb() or 0) > 0


def test_cgroup_v1_unlimited_sentinel_is_not_read_as_a_real_limit(tmp_path, monkeypatch):
    """cgroup v1 says "unlimited" with a near-2^63 number rather than a
    word, so it only looks like an enormous limit."""
    limit = tmp_path / "memory.limit_in_bytes"
    limit.write_text(str(2**63 - 1))
    monkeypatch.setattr(config_mod, "_CGROUP_MEMORY_LIMIT_PATHS", (str(limit),))
    usable = _usable_memory_gb()
    assert usable is None or usable < 1e6  # host memory, not 9.2 million GB


def test_missing_cgroup_files_are_not_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "_CGROUP_MEMORY_LIMIT_PATHS", (str(tmp_path / "nope"),))
    usable = _usable_memory_gb()
    assert usable is None or usable > 0


def test_secure_cookies_env_var_reaches_the_field(monkeypatch):
    """An exception to this file's "no straight env reads" rule, and the
    reason is the failure shape: every other OMNICHEST_* announces a mistake
    (a wrong path fails to open, a wrong number raises). A misspelt name
    HERE fails silently, as a security flag the operator switched on that
    simply never turns on - visible only by reading a Set-Cookie header.
    """
    monkeypatch.setenv("OMNICHEST_SECURE_COOKIES", "true")
    assert Config.from_env().secure_cookies is True


def test_secure_cookies_is_off_unless_asked_for(monkeypatch):
    """architecture.md's "HTTP only" is the default, and
    the wrong default here breaks the WebUI outright (see
    tests/unit/test_webui_cookies.py)."""
    monkeypatch.delenv("OMNICHEST_SECURE_COOKIES", raising=False)
    assert Config.from_env().secure_cookies is False


def test_extraction_timeout_defaults_to_the_base_constant(monkeypatch):
    monkeypatch.delenv("OMNICHEST_EXTRACTION_TIMEOUT_SECONDS", raising=False)
    assert Config.from_env().extraction_timeout_seconds == EXTRACTION_TIMEOUT_SECONDS


def test_extraction_timeout_can_be_raised_for_a_slower_box(monkeypatch):
    monkeypatch.setenv("OMNICHEST_EXTRACTION_TIMEOUT_SECONDS", "1800")
    assert Config.from_env().extraction_timeout_seconds == 1800


def test_the_suite_can_never_reach_the_production_appdata(isolated_appdata):
    """`pytest tests/` used to migrate, write rows into, and potentially
    convert the journal mode of ~/.local/share/omnichest3d/omnichest3d.db,
    because one integration test builds its config with Config.from_env()
    on purpose.

    The guard is tests/conftest.py's autouse session fixture. This asserts
    it is in force from the same angle any test would hit it - whatever
    Config.from_env() resolves to is the temporary appdata, not the
    installation - and requests the fixture by name so the assertion is
    tied to the guard itself rather than to a coincidence."""
    assert Config.from_env().config_path == isolated_appdata
    assert isolated_appdata != Path.home() / ".local/share/omnichest3d"


# --- The two model-size thresholds ---


def test_the_render_ceiling_is_derived_from_free_memory(monkeypatch):
    """A 4 GB container refuses a model the 15 GB dev VM renders fine.
    Measured ratio: a binary STL peaks at about six times its size - 600
    MB at 3.55 GB - and one render may use 75% of the machine by default
    - so the ceiling is free memory x 0.75 / 6."""
    monkeypatch.setattr(config_mod, "_memory_free_gb", lambda: 4.0)
    ceiling = _default_max_model_bytes()

    assert 0.49e9 < ceiling <= 0.5e9
    assert ceiling < 0.6e9  # the 600 MB STL, which really does need 3.55 GB


def test_the_share_of_memory_is_a_percentage_the_environment_starts_from(monkeypatch):
    monkeypatch.setattr(config_mod, "_memory_free_gb", lambda: 10.0)

    assert Config.from_env({**FOLDERS, "OMNICHEST_RENDER_MEMORY_PERCENT": "50"}).model_limit() == int(5e9 / 6.0)
    assert Config.from_env({**FOLDERS, "OMNICHEST_RENDER_MEMORY_PERCENT": "50"}).render_memory_percent == 50.0
    # Clamped rather than refused: this is the value a page starts from.
    assert Config.from_env({**FOLDERS, "OMNICHEST_RENDER_MEMORY_PERCENT": "250"}).render_memory_percent == 100.0


def test_a_15_gb_machine_draws_what_it_can_hold_and_refuses_what_it_cannot(monkeypatch):
    """Measured on a machine of 15 GB: a 1.10 GB binary STL peaked at
    6.25 GB and drew; one of 3.41 GB ran its worker past 15 GB."""
    monkeypatch.setattr(config_mod, "_memory_free_gb", lambda: 15.0)
    assert 1.10e9 < _default_max_model_bytes() < 3.41e9


def test_no_ceiling_when_the_machine_will_not_say_how_much_memory_it_has(monkeypatch):
    """0, not a guess. A guess in that direction refuses models that
    render perfectly well, and the broken-pool recovery covers the case
    this ceiling exists to avoid cheaply."""
    monkeypatch.setattr(config_mod, "_memory_free_gb", lambda: None)
    assert _default_max_model_bytes() == 0


def test_the_render_limit_can_be_turned_off(monkeypatch):
    monkeypatch.setenv("OMNICHEST_RENDER_MEMORY_PERCENT", "0")
    assert Config.from_env().model_limit() == 0  # explicitly no ceiling


def test_rendering_after_a_run_is_on_by_default(monkeypatch):
    """On, with the switch."""
    monkeypatch.delenv("OMNICHEST_RENDER_AFTER_RUN", raising=False)
    assert Config.from_env().render_after_run is True
    # And a hand-built Config agrees, so a test that does not say
    # otherwise exercises what ships.
    assert Config(
        stl_dl_path=Path("/dl"),
        stl_tmp_path=Path("/tmp"),
        stl_out_path=Path("/out"),
        config_path=Path("/cfg"),
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    ).render_after_run is True


def test_rendering_after_a_run_can_be_turned_off(monkeypatch):
    monkeypatch.setenv("OMNICHEST_RENDER_AFTER_RUN", "false")
    assert Config.from_env().render_after_run is False


# --- the 3D viewer's two limits ---


def test_the_viewer_limits_default_to_100_mb_and_1_gb(monkeypatch):
    monkeypatch.delenv("OMNICHEST_VIEWER_LARGE_MODEL_BYTES", raising=False)
    monkeypatch.delenv("OMNICHEST_VIEWER_MAX_MODEL_BYTES", raising=False)
    cfg = Config.from_env()

    assert cfg.viewer_large_model_bytes == DEFAULT_VIEWER_LARGE_MODEL_BYTES == 100_000_000
    # 1 GB - a big model loads in full rather than being reduced to
    # garbage.
    assert cfg.viewer_max_model_bytes == DEFAULT_VIEWER_MAX_MODEL_BYTES == 1_000_000_000


def test_a_hand_built_config_gets_the_same_viewer_limits(tmp_path):
    """Every test builds Config(...) by hand, so its defaults are the ones
    most of the suite actually runs under."""
    cfg = Config(
        stl_dl_path=tmp_path, stl_tmp_path=tmp_path, stl_out_path=tmp_path, config_path=tmp_path,
        log_level="INFO", free_space_floor_gb=0.0, free_space_safety_margin=1.0,
    )
    assert (cfg.viewer_large_model_bytes, cfg.viewer_max_model_bytes) == (100_000_000, 1_000_000_000)


def test_the_viewer_limits_can_be_overridden_and_turned_off(monkeypatch):
    monkeypatch.setenv("OMNICHEST_VIEWER_LARGE_MODEL_BYTES", "0")
    monkeypatch.setenv("OMNICHEST_VIEWER_MAX_MODEL_BYTES", "400000000")
    cfg = Config.from_env()

    assert cfg.viewer_large_model_bytes == 0  # never warn
    assert cfg.viewer_max_model_bytes == 400_000_000


def test_a_negative_viewer_limit_means_no_limit_rather_than_refusing_everything(monkeypatch):
    monkeypatch.setenv("OMNICHEST_VIEWER_MAX_MODEL_BYTES", "-1")
    assert Config.from_env().viewer_max_model_bytes == 0


def test_the_viewer_cache_defaults_to_two_gibibytes(monkeypatch):
    monkeypatch.delenv("OMNICHEST_VIEWER_CACHE_BYTES", raising=False)
    cfg = Config.from_env()

    assert cfg.viewer_cache_bytes == DEFAULT_VIEWER_CACHE_BYTES == 2_147_483_648


def test_the_viewer_cache_can_be_overridden_and_turned_off(monkeypatch):
    monkeypatch.setenv("OMNICHEST_VIEWER_CACHE_BYTES", "0")
    assert Config.from_env().viewer_cache_bytes == 0  # no cap
    monkeypatch.setenv("OMNICHEST_VIEWER_CACHE_BYTES", "500000000")
    assert Config.from_env().viewer_cache_bytes == 500_000_000


# --- a misspelt OMNICHEST_* name ------------------------


def test_a_misspelt_name_stops_everything_and_names_the_right_one():
    """`OMNICHEST_STL_OUT` for `OMNICHEST_STL_OUT_PATH` used to be ignored in silence,
    and the default it fell back to is the development machine's real
    library - where a run deletes sources. The name is said before a folder
    that is missing for it."""
    with pytest.raises(ConfigError, match="Did you mean OMNICHEST_STL_DL_PATH"):
        Config.from_env(environ={"OMNICHEST_STL_DL": "/scratch/dl"})
    with pytest.raises(ConfigError) as caught:
        Config.from_env(environ={**FOLDERS, "OMNICHEST_STL_OUT": "/scratch/stl_out"})

    assert "OMNICHEST_STL_OUT is not a setting" in str(caught.value)
    assert "Did you mean OMNICHEST_STL_OUT_PATH?" in str(caught.value)


def test_the_name_that_actually_went_wrong_once_is_caught():
    """A probe set OMNICHEST_CONFIG and read the live database."""
    with pytest.raises(ConfigError, match="Did you mean OMNICHEST_CONFIG_PATH"):
        Config.from_env(environ={**FOLDERS, "OMNICHEST_CONFIG": "/tmp/scratch", "OMNICHEST_STL_DL_PATH": "/tmp/x"})


def test_every_unknown_name_is_listed_and_one_near_nothing_gets_no_guess():
    with pytest.raises(ConfigError) as caught:
        Config.from_env(environ={**FOLDERS, "OMNICHEST_ZZZ": "1", "OMNICHEST_QQQ": "2"})

    assert "Did you mean" not in str(caught.value)
    assert "OMNICHEST_QQQ is not a setting" in str(caught.value)
    assert "1 more unknown: OMNICHEST_ZZZ" in str(caught.value)


def test_names_other_tools_read_are_not_mistaken_for_typos():
    environ = {**FOLDERS, **dict.fromkeys(config_mod.OTHER_ENV_VARS, "x")}
    environ["OMNICHEST_STL_OUT_PATH"] = "/scratch/stl_out"

    assert Config.from_env(environ=environ).stl_out_path == Path("/scratch/stl_out")


def test_other_variables_are_none_of_its_business():
    assert Config.from_env(environ={**FOLDERS, "HOME": "/root", "PATH": "/bin", "OMNICHESTX": "1"}).webui_port == 9791


def test_an_explicit_environ_is_all_that_is_read(monkeypatch):
    """Tests pass their own mapping instead of touching the process
    environment - and the process environment then cannot leak in."""
    monkeypatch.setenv("OMNICHEST_WEBUI_PORT", "1234")

    assert Config.from_env(environ={**FOLDERS, "OMNICHEST_WEBUI_PORT": "4321"}).webui_port == 4321
    assert Config.from_env(environ=FOLDERS).webui_port == 9791


def test_the_config_names_are_exactly_what_from_env_reads():
    """CONFIG_ENV_VARS is written out by hand; test_docs reads config.py's
    source for the names it actually reads. They must be the same set,
    or a new setting would be refused as a typo."""
    from tests.unit.test_docs import _declared_env_vars

    assert config_mod.CONFIG_ENV_VARS == set(_declared_env_vars())


def _names_read_outside_config() -> set[str]:
    """Every OMNICHEST_* name read or set by code: Python's environ/getenv and
    monkeypatch.setenv calls, Go's os.Getenv, and shell ${OMNICHEST_...}. This
    file is left out: it sets unknown names on purpose."""
    root = Path(__file__).resolve().parents[2]
    pattern = re.compile(
        r"""(?:environ\.get|getenv|setenv|delenv|os\.Getenv)\(\s*["'](OMNICHEST_[A-Z0-9_]+)["']|\$\{(OMNICHEST_[A-Z0-9_]+)"""
    )
    found = set()
    for folder in ("omnichest3d", "tools", "scripts", "tests", "helper"):
        for path in (root / folder).rglob("*"):
            if path.suffix not in (".py", ".sh", ".go") or ".venv" in path.parts or path == Path(__file__).resolve():
                continue
            for match in pattern.finditer(path.read_text(errors="replace")):
                found.add(match.group(1) or match.group(2))
    return found


def test_every_name_the_code_reads_is_known():
    found = _names_read_outside_config()

    assert found, "the scan found nothing - is it looking in the right place?"
    assert found <= config_mod.KNOWN_ENV_VARS, found - config_mod.KNOWN_ENV_VARS


def test_the_cli_refuses_to_start_on_a_misspelt_name(monkeypatch, tmp_path, capsys):
    from omnichest3d.cli import main

    monkeypatch.setenv("OMNICHEST_CONFIG_PATH", str(tmp_path / "config"))
    monkeypatch.setenv("OMNICHEST_STL_OUT", str(tmp_path / "stl_out"))

    assert main(["library"]) == 2

    err = capsys.readouterr().err
    assert "OMNICHEST_STL_OUT is not a setting" in err
    assert "OMNICHEST_STL_OUT_PATH" in err
    assert not (tmp_path / "config").exists()


# --- the folders without a default ---


@pytest.mark.parametrize(
    "environ, said",
    [
        (
            {},
            "OMNICHEST_STL_DL_PATH and OMNICHEST_STL_TMP_PATH are not set. Nothing was done: set "
            "OMNICHEST_STL_DL_PATH to the folder with the downloads, and OMNICHEST_STL_TMP_PATH to a folder for "
            "unpacking archives.",
        ),
        (
            {"OMNICHEST_STL_DL_PATH": "/scratch/dl", "OMNICHEST_STL_TMP_PATH": " "},
            "OMNICHEST_STL_TMP_PATH is not set. Nothing was done: set OMNICHEST_STL_TMP_PATH to a folder for "
            "unpacking archives.",
        ),
    ],
)
def test_a_folder_that_is_not_set_stops_the_program_and_is_named(environ, said):
    """They fell back on the development server's own folders, and a run
    deletes the downloads it has filed."""
    with pytest.raises(ConfigError) as caught:
        Config.from_env(environ=environ)

    assert str(caught.value) == said


def test_a_command_without_the_folders_touches_no_database(monkeypatch, tmp_path, capsys):
    from omnichest3d.cli import main

    monkeypatch.setenv("OMNICHEST_CONFIG_PATH", str(tmp_path / "appdata"))
    monkeypatch.delenv("OMNICHEST_STL_DL_PATH")

    assert main(["status"]) == 2
    assert "omnichest3d: OMNICHEST_STL_DL_PATH is not set." in capsys.readouterr().err
    assert not (tmp_path / "appdata").exists()


# --- several libraries in OMNICHEST_STL_OUT_PATH ---


def test_several_libraries_are_separated_by_a_bar():
    """Blanks and a trailing bar are nothing, the same path twice is one
    library, and a path holding a colon - the old separator - survives."""
    several = "/mnt/stl_lib | |/mnt/share:2/Models|/mnt/stl_lib|"
    config = Config.from_env(environ={**FOLDERS, "OMNICHEST_STL_OUT_PATH": several})

    assert config.stl_out_path == Path("/mnt/stl_lib")
    assert config.library_paths == (Path("/mnt/stl_lib"), Path("/mnt/share:2/Models"))


@pytest.mark.parametrize("libraries", [{}, {"OMNICHEST_STL_OUT_PATH": " | "}], ids=["not set", "set to nothing"])
def test_a_library_variable_with_nothing_in_it_names_no_library(libraries):
    """What a container's image sets: its libraries are added on the
    Libraries page. It once stopped the program, when it read as the
    current folder."""
    config = Config.from_env(environ={**FOLDERS, **libraries})

    assert config.stl_out_path is None
    assert config.library_paths == ()
    assert config.print_archive_roots == ()


def test_print_archive_folders_are_separated_by_a_bar_too():
    config = Config.from_env(environ={**FOLDERS, "OMNICHEST_PRINT_ARCHIVE_PATHS": "/prints|/more:prints|"})

    assert config.print_archive_roots == (Path("/prints"), Path("/more:prints"))


def test_an_unset_print_archive_reads_every_library():
    config = Config.from_env(environ={**FOLDERS, "OMNICHEST_STL_OUT_PATH": "/mnt/stl_lib|/mnt/Models"})

    assert config.print_archive_roots == (Path("/mnt/stl_lib"), Path("/mnt/Models"))


def test_a_render_costs_its_size_at_its_weight_and_its_format_s_fixed_memory(monkeypatch):
    """Every size guard holds render_cost_bytes against the limits, in
    binary-STL bytes. An FBX costs 1 GB whatever its size, the reader
    loaded, and 42x its size: 7x and a sixth of a GB of STL."""
    from omnichest3d import config as config_module
    from omnichest3d.config import render_cost_bytes

    monkeypatch.setattr(config_module, "ufbx_built", lambda: False)  # assimp's; ufbx's is test_fbx_mesh's
    assert render_cost_bytes("stl", 300_000_000) == 300_000_000
    assert render_cost_bytes(".OBJ", 100_000_000) == 130_000_000
    assert render_cost_bytes("fbx", 330_000_000) == int(330_000_000 * 7.0 + 1e9 / 6.0)
    assert render_cost_bytes("FBX", 0) == int(1e9 / 6.0)
    assert render_cost_bytes("scad", 50_000_000) == 50_000_000  # not measured: its size



# --- A container's settings ---


@pytest.mark.parametrize(
    "name, attribute, default",
    [
        ("OMNICHEST_LOG_LEVEL", "log_level", "INFO"),
        ("OMNICHEST_FREE_SPACE_FLOOR_GB", "free_space_floor_gb", 50.0),
        ("OMNICHEST_WEBUI_PORT", "webui_port", 9791),
        ("OMNICHEST_SAVE_FULL_SIZE_PREVIEWS", "save_full_size_previews", True),
        ("OMNICHEST_RENDER_AFTER_RUN", "render_after_run", True),
        ("OMNICHEST_FREE_SPACE_SAFETY_MARGIN", "free_space_safety_margin", 1.15),
    ],
)
def test_a_variable_set_to_nothing_takes_its_default(name, attribute, default):
    """An Unraid template passes a field left empty as `NAME=`. It read as
    the current folder for a path, "no" for a yes-or-no, and a traceback
    for a number."""
    for empty in ("", "  "):
        assert getattr(Config.from_env(environ={**FOLDERS, name: empty}), attribute) == default


@pytest.mark.parametrize(
    "name", ["OMNICHEST_WEBUI_PORT", "OMNICHEST_FREE_SPACE_FLOOR_GB", "OMNICHEST_THUMBNAIL_WORKERS"]
)
def test_a_number_that_is_none_stops_the_program_with_a_sentence(name):
    with pytest.raises(ConfigError, match=f"{name} is 'many', which is no"):
        Config.from_env(environ={**FOLDERS, name: "many"})


def test_the_config_folder_named_needs_no_home_folder(monkeypatch):
    """A container runs as a user given by number alone, who has no home
    folder, and Path.home() raises for that user."""

    def no_home():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", staticmethod(no_home))

    assert Config.from_env(environ={**FOLDERS, "OMNICHEST_CONFIG_PATH": "/config"}).config_path == Path("/config")
    with pytest.raises(ConfigError, match="OMNICHEST_CONFIG_PATH is not set, and this user has no home folder"):
        Config.from_env(environ=FOLDERS)
    with pytest.raises(ConfigError, match="no home folder"):
        Config.from_env(environ={**FOLDERS, "OMNICHEST_CONFIG_PATH": ""})


def test_the_log_goes_to_the_console_too_only_when_asked():
    assert Config.from_env(environ=FOLDERS).log_to_stderr is False
    assert Config.from_env(environ={**FOLDERS, "OMNICHEST_LOG_TO_STDERR": "true"}).log_to_stderr is True


def test_free_memory_in_a_container_is_what_its_use_leaves_of_its_limit(tmp_path, monkeypatch):
    """Measured each time it is asked, a container's free memory is its
    limit less what its processes use, the file cache the kernel takes
    back not counted as use, and never more than the host has free."""
    limit, current, stat = tmp_path / "memory.max", tmp_path / "memory.current", tmp_path / "memory.stat"
    limit.write_text("8000000000\n")
    current.write_text("3000000000\n")
    stat.write_text("anon 2000000000\nfile 1200000000\ninactive_file 1000000000\n")
    monkeypatch.setattr(config_mod, "_CGROUP_MEMORY_LIMIT_PATHS", (str(limit),))
    monkeypatch.setattr(config_mod, "_CGROUP_MEMORY_USE_PATHS", ((str(current), str(stat), "inactive_file"),))
    host = [100.0]
    monkeypatch.setattr(config_mod, "_host_available_gb", lambda: host[0])

    assert config_mod._memory_free_gb() == pytest.approx(6.0)  # 8 less 3 used, 1 of it cache
    current.write_text("7500000000\n")
    assert config_mod._memory_free_gb() == pytest.approx(1.5)
    host[0] = 1.0
    assert config_mod._memory_free_gb() == pytest.approx(1.0)
    monkeypatch.setattr(config_mod, "_CGROUP_MEMORY_LIMIT_PATHS", (str(tmp_path / "none"),))
    assert config_mod._memory_free_gb() == 1.0  # no limit: the host's own figure


def test_the_limit_is_measured_each_time_it_is_asked(monkeypatch):
    """Memory a VM took after the server started is no longer counted, and
    what the tool's own renders have taken since they began comes back to
    the limit. A Config built by hand keeps its fixed one."""
    free = iter([10.0, 4.0, 4.0])
    monkeypatch.setattr(config_mod, "_memory_free_gb", lambda: next(free))
    config = Config.from_env(FOLDERS)

    assert config.model_limit() == int(7.5e9 / 6.0)
    assert config.model_limit() == int(3e9 / 6.0)  # a VM took 6 GB
    assert config.model_limit(held_bytes=6_000_000_000) == int(7.5e9 / 6.0)
    assert dataclasses.replace(config, measure_memory=False, max_model_bytes=5).model_limit() == 5
