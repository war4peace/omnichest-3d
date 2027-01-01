"""Thin subprocess wrappers around the archive-tool CLIs.

Command flags confirmed by empirically testing against real downloads
(read-only list/test operations only):
- unrar x / unrar t correctly span .partN.rar and classic .rNN
  multi-volume sets when pointed at the first part.
- 7z spans the same multi-volume sets too - but only to LIST them.

**7-Zip cannot extract RAR at all here, and lists one perfectly well.**
It carries the Rar and Rar5 format handlers, so headers parse and `7z l`
is complete and correct; `7z i` shows no RAR codec among its decoders,
so every compressed entry comes back "Unsupported Method" with exit 2.
Found on a real 2.3 GB pack that had passed every check upstream,
because every check upstream asks whether the archive can be READ.
Anything holding RAR content goes to unrar, and execution/dispatch.py
reassembles a `.001` split of one rather than handing it to 7z
(is_reassembled_rar_split).

Exit code 1 means "non-fatal warning" for all three tools (unzip: "one
or more warning errors ... but archive was suitable for processing
anyhow"; 7z and unrar document the same convention) — NOT a real
failure. Confirmed against real downloads: two legitimate zips
(backslash-path-separator warnings) and a reassembled DASH_DASH_NNN
concat (a harmless "extra bytes ... (attempting to process anyway)"
warning) all exited 1 while extracting their content correctly —
treating exit 1 as failure would delete real, successfully-extracted
content. Exit codes >= 2 are real failures. Never raises — the caller
(execution/dispatch.py) decides whether the final result means
EXTRACTION_FAILURE.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
import zipfile
import zlib
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from omnichest3d import needed
from omnichest3d.constants import (
    EXTRACTION_TIMEOUT_SECONDS,
    MIN_EXTRACTION_BYTES_PER_SECOND,
    SEVEN_Z_BIN,
    UNRAR_BIN,
    UNZIP_BIN,
)


#: The locale every archive tool runs under, whatever the server's.
#: `unzip` and `unrar` write a member's name in their locale's character
#: set, and under `LC_ALL=C` neither can: in scratch runs `unrar` wrote
#: `Café.stl` as `Caf` and failed outright on `日本.stl`, `unzip` escaped
#: Info-ZIP's Unicode names to `#U00e9`, and the run filed the pack
#: under those names and deleted its source. Python already coerces a
#: bare C locale to C.UTF-8 for itself and every program it starts (PEP
#: 538), but not an LC_ALL someone set. C.UTF-8 is built into glibc from
#: 2.35 and ships in every Debian-based image; where it is missing, a
#: tool falls back to C, which is how every tool ran before.
TOOL_LOCALE = "C.UTF-8"


def tool_environment() -> dict[str, str]:
    """The server's environment, with LC_ALL set to TOOL_LOCALE. Read at
    each call rather than once, as subprocess itself would read it."""
    return {**os.environ, "LC_ALL": TOOL_LOCALE}


@dataclass(frozen=True)
class ExtractResult:
    success: bool
    warning: bool
    exit_code: int
    stdout: str
    stderr: str
    # A timeout is not the same failure as a broken archive, and the
    # human action differs: "run it again" vs "go look at this file".
    # A field rather than a substring search on stderr - "timed out" is
    # subprocess's phrasing, not ours, and a tool is free to print it.
    timed_out: bool = False
    # The program itself is not installed - the archive was never read,
    # so nothing here says anything about it.
    tool_missing: bool = False
    # Killed on the caller's Stop before it finished: nothing about the
    # archive either.
    stopped: bool = False

    @property
    def password_protected(self) -> bool:
        """The archive is encrypted and nobody can give it a password.

        A property rather than a field because it is read off what the
        tool said, and every caller of _run gets it for free."""
        return bool(_PASSWORD_REFUSED.search(f"{self.stdout}\n{self.stderr}"))


#: "Do not ask for a password". Every tool invocation in this module
#: carries the one for its program, because an encrypted archive must
#: fail at once rather than wait.
#:
#: `stdin=DEVNULL` in _run was the first half and is not enough on its
#: own - measured here, from a session with a terminal: 7z gives up
#: immediately once stdin is /dev/null, but `unzip` opens `/dev/tty`
#: itself and **still waited out its whole budget**. With these it
#: answers in 0.05 s.
#:
#: They are an empty password, not a refusal switch, except for unrar
#: which has a real one. An empty password is never right for an
#: encrypted archive and never consulted for an unencrypted one, so
#: nothing that worked before changes.
NO_PASSWORD_UNZIP = ("-P", "")
NO_PASSWORD_UNRAR = "-p-"
NO_PASSWORD_7Z = "-p"

#: What each tool says when the archive wanted one anyway. Matched
#: rather than inferred from the exit code, which says only "something
#: went wrong", exactly like _MISSING_VOLUME_LINE below.
_PASSWORD_REFUSED = re.compile(
    r"wrong password"
    r"|incorrect password"
    r"|unable to get password"
    r"|cannot open encrypted archive"
    r"|password is incorrect"
    r"|encrypted .*password",
    re.IGNORECASE,
)

#: A probe is a listing, and an encrypted archive fails it in
#: milliseconds - but a truncated one can take longer, and this is only
#: ever asked about an archive that has already failed. Bounded well
#: under the extraction budget so a second question cannot cost what the
#: first one did.
_PASSWORD_PROBE_TIMEOUT_SECONDS = 20


@dataclass(frozen=True)
class ArchiveEntry:
    relative_path: str
    size_bytes: int
    # The file's CRC32 as the archive's own header records it, so the
    # file can be compared with the library without being extracted.
    # Every real file carries one - 5,659 of the 5,673 across 217 real
    # archives, the rest empty folder markers and split-RAR fragments.
    # None only when the listing did not say, which a caller must treat
    # as "not known", never as a match.
    crc32: int | None = None


def _crc_field(value: str | None, size_bytes: int) -> int | None:
    """A header's CRC field as an int. An empty file's CRC32 is 0 by
    definition, and 7-Zip prints nothing for one."""
    if value:
        try:
            return int(value, 16)
        except ValueError:
            return None
    return 0 if size_bytes == 0 else None


MISSING_ABSENT = "absent"
MISSING_CHECKSUM = "checksum"


@dataclass(frozen=True)
class MissingFile:
    """One file an archive promised and the extraction did not deliver.

    `reason` separates the two ways that happens, because they look
    nothing alike on disk: 'absent' means the file is simply not there
    (unrar deletes what fails its checksum), 'checksum' means the tool
    wrote a full-length file of garbage and said so (unzip and 7z both
    do this - measured, the damaged member came out at exactly its
    recorded 200,000 bytes, so nothing but the tool's own report
    distinguishes it from a good one).
    """

    relative_path: str
    size_bytes: int
    reason: str


# The three tools' own words for "this file did not survive", captured
# from real output rather than from documentation:
#
#   unzip:  "  inflating: /dest/sub dir/bad file.stl   bad CRC 0df84021  (should be b6e45bcd)"
#   7z:     "ERROR: CRC Failed : keep me.stl"
#   unrar:  "…/Hedgehogosaur_male_body_Pose01.lys - checksum error"
#
# Each pattern captures a path that MAY CONTAIN SPACES, so every one is
# anchored on the tool's own marker text rather than on whitespace
# splitting - the real Vol 7 paths are full of spaces and parentheses.
# And each stays on ONE LINE of one stream. unzip often writes the name
# to stdout and " bad CRC ..." to stderr, and a pattern that ran from the
# end of the one into the other named the last file unpacked, a good one.
# unzip names the DESTINATION path and the other two name the path
# inside the archive, which _as_relative below resolves uniformly.
_CHECKSUM_PATTERNS = {
    "zip": (re.compile(r"^[^\S\n]*\S+:[^\S\n]+(?P<path>.+?)[^\S\n]+bad CRC\b", re.MULTILINE),),
    "7z": (re.compile(r"^ERROR: (?:CRC Failed|Data Error)\s*:\s*(?P<path>.+?)\s*$", re.MULTILINE),),
    "rar": (re.compile(r"^(?P<path>.+?) - (?:checksum error|CRC failed)\s*$", re.MULTILINE),),
}


def damaged_zip_members(archive: Path) -> list[str]:
    """Every member of a zip whose bytes do not match its stored CRC,
    read authoritatively rather than parsed.

    unzip has TWO failure modes and only one of them names a file:
    `bad CRC <a> (should be <b>)` carries the path, while
    `invalid compressed data to inflate` - what a damaged deflate stream
    usually produces - is printed to stderr with no filename at all.
    Both were reproduced against the real binary. Parsing can only ever
    catch the first, so zip gets this instead: `zipfile` re-reads each
    member and reports exactly which ones fail, with no output format to
    depend on.

    It costs a second pass over the archive, which is why it is on the
    FAILURE path only - a rare event, and the same read a person would
    do by hand before deciding whether a download is worth keeping.

    rar and 7z have no equivalent in the standard library, so they stay
    on the patterns above; for rar it barely matters, since unrar deletes
    what it cannot verify and the listing diff sees the hole.
    """
    try:
        with zipfile.ZipFile(archive) as zf:
            damaged = []
            for info in zf.infolist():
                if info.is_dir():
                    continue
                try:
                    with zf.open(info) as member:
                        while member.read(1 << 20):
                            pass
                # zlib.error is the one that matters and the one that is
                # easy to miss: a damaged deflate stream raises
                # "invalid distance code" from the decompressor, NOT
                # BadZipFile, which is only raised for a CRC mismatch
                # after a stream that inflated cleanly.
                except (zipfile.BadZipFile, zlib.error, OSError, EOFError, ValueError):
                    damaged.append(info.filename)
            return damaged
    except (zipfile.BadZipFile, OSError):
        # Unopenable is not "every member is damaged" - it is "we know
        # nothing", which the caller must treat as a plain failure.
        return []


def _as_relative(candidate: str, dest_dir: Path) -> str | None:
    """A parsed path, resolved to a real file inside dest_dir, or None.

    Requiring the file to EXIST is what makes parsing tool output safe
    enough to act on. A pattern that matches the wrong text, or a tool
    that changes its wording, yields a path that is not there - and the
    caller then falls back to failing the unit exactly as it does today,
    rather than to deleting something it guessed at.
    """
    path = Path(candidate)
    if path.is_absolute():
        try:
            relative = path.resolve().relative_to(dest_dir.resolve())
        except (ValueError, OSError):
            return None
    else:
        relative = path
    full = dest_dir / relative
    return relative.as_posix() if full.is_file() else None


def checksum_failures(
    result: ExtractResult, ext: str, dest_dir: Path, extra_candidates: Sequence[str] = ()
) -> list[str]:
    """The paths reported as damaged, kept only where the file really is
    on disk. Relative to dest_dir, sorted.

    `extra_candidates` is for names established some way other than
    reading the tool's output - damaged_zip_members above - and goes
    through the same on-disk check, so one path cannot enter by a route
    that skips the guard.
    """
    found: set[str] = set()
    for candidate in extra_candidates:
        relative = _as_relative(candidate, dest_dir)
        if relative is not None:
            found.add(relative)
    for pattern in _CHECKSUM_PATTERNS.get(ext, ()):
        for said in (result.stdout, result.stderr):
            for match in pattern.finditer(said):
                relative = _as_relative(match.group("path").strip(), dest_dir)
                if relative is not None:
                    found.add(relative)
    return sorted(found)


def effective_timeout_seconds(base_seconds: int, estimated_extracted_bytes: int | None) -> int:
    """The time budget for extracting a unit that will produce roughly
    `estimated_extracted_bytes` of output.

    Never smaller than `base_seconds`: the scaling only ever adds
    headroom, so a small unit behaves exactly as it did before. Callers
    that have no estimate (or a zero one) pass None and get the base.

    The estimate the runner passes is
    SpaceEstimate.estimated_extracted_bytes, which is exact for most real
    units - planning/freespace.py lists the archive and caches the result
    per content fingerprint - and includes the free-space safety margin.
    For a time budget that extra margin is simply more headroom, which is
    the harmless direction.
    """
    if not estimated_extracted_bytes:
        return base_seconds
    return max(base_seconds, int(estimated_extracted_bytes // MIN_EXTRACTION_BYTES_PER_SECOND))


#: Which program reads which archive, for saying so when one is absent.
#: `unrar` must be the non-free one - `unrar-free` cannot read RAR5 -
#: which is the likeliest thing to be missing in an image somebody built
#: themselves.
TOOL_FOR_EXT = {
    "zip": UNZIP_BIN,
    "rar": UNRAR_BIN,
    "7z": SEVEN_Z_BIN,
}


def tool_for_ext(ext: str) -> str | None:
    """The program that reads `ext`, or None for a format read by
    whichever of them the caller reaches for."""
    return TOOL_FOR_EXT.get(ext.lower().lstrip("."))


def tools() -> tuple[str, ...]:
    """The three archive programs."""
    return UNZIP_BIN, UNRAR_BIN, SEVEN_Z_BIN


def tool_is_installed(tool: str) -> bool:
    return shutil.which(tool) is not None


def missing_tools() -> list[str]:
    """Which of the three archive programs are not installed. Asked at
    startup, by the dashboard, and by the completeness check when a
    listing fails."""
    return [tool for tool in tools() if not tool_is_installed(tool)]


def _run(
    cmd: list[str], timeout_seconds: int = EXTRACTION_TIMEOUT_SECONDS, cancel: threading.Event | None = None
) -> ExtractResult:
    """Run one archive tool. Never raises. With `cancel`, the tool is
    watched every half second and killed once the event is set, the
    result saying `stopped` (one archive can take more than a minute, so
    a Stop honored between archives only would come late).

    `errors="replace"` rather than `text=True`: text mode decodes
    strictly as UTF-8, and a tool echoing a member name in a legacy
    encoding - a CP437 zip, a 7z built from a non-UTF-8 Unix file name -
    raised UnicodeDecodeError out of here and ended the whole pre-check.
    A replaced character can only make a name fail to match, which every
    caller already handles. Not `surrogateescape`: those surrogates break
    json.dumps in the journal.

    `stdin=DEVNULL` so a tool never waits on a terminal: 7z and unrar
    prompt for an encrypted archive's password when stdin is a tty, and
    from the CLI each call would then sit out its whole budget.

    `env=tool_environment()`, so the names a tool lists and writes are
    the archive's own, and its output is the UTF-8 this decodes.
    """
    if cancel is not None:
        return _run_watched(cmd, timeout_seconds, cancel)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            env=tool_environment(),
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as e:
        # TimeoutExpired carries bytes whatever the text setting was.
        partial = e.stdout.decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        return ExtractResult(
            success=False,
            warning=False,
            exit_code=-1,
            stdout=partial,
            stderr=f"timed out: {e}",
            timed_out=True,
        )
    except OSError as e:
        # A program that is not installed is not a broken archive, and
        # the caller has to be able to tell.
        _say_if_missing(cmd, e)
        return ExtractResult(
            success=False,
            warning=False,
            exit_code=-1,
            stdout="",
            stderr=str(e),
            tool_missing=isinstance(e, FileNotFoundError),
        )
    return ExtractResult(
        success=proc.returncode in (0, 1),
        warning=proc.returncode == 1,
        exit_code=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
    )


def _say_if_missing(cmd: list[str], error: OSError) -> None:
    """The program was needed and is not installed: its warning comes back
    if it was dismissed."""
    if isinstance(error, FileNotFoundError):
        needed.tell(needed.ARCHIVE_PROGRAM + cmd[0])


#: How often a watched tool is looked at for a Stop.
_STOP_POLL_SECONDS = 0.5


def _run_watched(cmd: list[str], timeout_seconds: int, cancel: threading.Event) -> ExtractResult:
    """`_run` for a caller with a Stop: the same tool, the same budget,
    looked at every half second; killed on the Stop or at the budget's
    end, as a render over its limit is."""
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            env=tool_environment(),
            encoding="utf-8",
            errors="replace",
        )
    except OSError as e:
        _say_if_missing(cmd, e)
        return ExtractResult(
            success=False, warning=False, exit_code=-1, stdout="", stderr=str(e),
            tool_missing=isinstance(e, FileNotFoundError),
        )
    deadline = time.monotonic() + timeout_seconds
    while True:
        try:
            out, err = proc.communicate(timeout=_STOP_POLL_SECONDS)
        except subprocess.TimeoutExpired:
            if cancel.is_set():
                proc.kill()
                proc.communicate()
                return ExtractResult(
                    success=False, warning=False, exit_code=-1, stdout="", stderr="stopped on request", stopped=True
                )
            if time.monotonic() >= deadline:
                proc.kill()
                out, _err = proc.communicate()
                return ExtractResult(
                    success=False, warning=False, exit_code=-1, stdout=out or "",
                    stderr=f"timed out after {timeout_seconds} s", timed_out=True,
                )
            continue
        return ExtractResult(
            success=proc.returncode in (0, 1),
            warning=proc.returncode == 1,
            exit_code=proc.returncode,
            stdout=out,
            stderr=err,
        )


def extract_zip(
    archive: Path, dest: Path, timeout_seconds: int = EXTRACTION_TIMEOUT_SECONDS, cancel: threading.Event | None = None
) -> ExtractResult:
    return _run([UNZIP_BIN, *NO_PASSWORD_UNZIP, "-o", str(archive), "-d", str(dest)], timeout_seconds, cancel)


# unrar's own words for "this file stops before the archive does", and
# the one exception to this module's exit-code-1-is-a-warning rule.
#
# RAR is the only format with this hole, because it reads FORWARD from
# the start: a download stopped half way still has valid headers at the
# front, so `unrar lt` lists what arrived, prints this to stderr, and
# exits 1 - a warning, which every other caller here is right to treat
# as success. Measured on the first 300 MB of a real 3.0 GB archive
# still downloading into stl_dl:
#
#   unrar lt  ->  exit 1, 6 of the archive's entries, message on STDERR
#   unrar x   ->  exit 3, message on STDERR
#
# The listing is what did the damage. execution/dispatch.py reconciles a
# failed extraction against it, so a truncated listing made a truncated
# download look like an ordinary damaged archive: the pack was recorded
# with the files that had arrived, and the runner then deleted the
# source the download manager was still writing to.
#
# zip and 7z need no equivalent: both keep their directory at the END of
# the file, so a truncated one cannot be listed at all and the "no
# listing, no partial" refusal already holds.
_TRUNCATED_RAR = re.compile(r"Unexpected end of archive", re.IGNORECASE)


def _refuse_if_truncated(result: ExtractResult) -> ExtractResult:
    """Turn unrar's truncation warning into a real failure.

    Both streams are checked because the message is on stderr, which is
    exactly where the parsing code was not looking - `list_rar_contents`
    reads only stdout, so the entries came back looking clean.

    Applied to extraction as well as listing, even though the measured
    `unrar x` already exits 3 on its own: the exit code depends on where
    in the file the download stopped, and an extraction that came back
    exit 1 with a short listing would record a truncated pack as a
    complete success - worse than the bug this closes.
    """
    if not _TRUNCATED_RAR.search(f"{result.stdout}\n{result.stderr}"):
        return result
    return replace(result, success=False, warning=False)


def extract_rar(
    archive_or_first_part: Path,
    dest: Path,
    timeout_seconds: int = EXTRACTION_TIMEOUT_SECONDS,
    cancel: threading.Event | None = None,
) -> ExtractResult:
    return _refuse_if_truncated(
        _run(
            [UNRAR_BIN, "x", "-o+", "-y", NO_PASSWORD_UNRAR, str(archive_or_first_part), f"{dest}/"],
            timeout_seconds,
            cancel,
        )
    )


def extract_7z(
    archive_or_first_part: Path,
    dest: Path,
    timeout_seconds: int = EXTRACTION_TIMEOUT_SECONDS,
    cancel: threading.Event | None = None,
) -> ExtractResult:
    return _run(
        [SEVEN_Z_BIN, "x", f"-o{dest}", "-aoa", "-y", NO_PASSWORD_7Z, str(archive_or_first_part)],
        timeout_seconds,
        cancel,
    )


# --- Listing (read-only, zero writes - used to verify duplicate-pair
# content per architecture.md's "Archive intake" section, not for
# extraction). Every function returns None on any failure (corrupt
# archive, tool error, unreadable) rather than raising - the caller's
# safe fallback is "couldn't verify", never "assume it's fine".
#
# These deliberately keep _run's flat default budget rather than a unit's
# scaled one: a listing produces no output, so there is nothing for a
# size-scaled budget to scale with, and a listing that has not answered
# in EXTRACTION_TIMEOUT_SECONDS is pathological at any archive size. ---


def list_zip_contents(archive: Path) -> list[ArchiveEntry] | None:
    try:
        with zipfile.ZipFile(archive) as zf:
            return [ArchiveEntry(i.filename, i.file_size, i.CRC) for i in zf.infolist() if not i.is_dir()]
    except (zipfile.BadZipFile, OSError):
        return None


def _parse_kv_blocks(text: str, sep: str) -> list[dict[str, str]]:
    """Splits text on blank lines into blocks, each block parsed as
    "Key<sep>Value" lines into a dict. Shared by the rar/7z technical
    listing parsers, whose block-structured output is exactly this
    shape (unrar's "Key: Value" via `lt`, 7z's "Key = Value" via
    `-slt`) - chosen specifically over the columnar listing modes
    (`unrar v`, `7z l`) since a filename containing spaces breaks naive
    column splitting but never breaks this line-based key/value parse.
    """
    blocks: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            if current:
                blocks.append(current)
                current = {}
            continue
        if sep not in line:
            continue
        key, value = line.split(sep, 1)
        current[key.strip()] = value.strip()
    if current:
        blocks.append(current)
    return blocks


def list_rar_contents(archive: Path) -> list[ArchiveEntry] | None:
    result = _refuse_if_truncated(_run([UNRAR_BIN, "lt", NO_PASSWORD_UNRAR, str(archive)]))
    if not result.success:
        return None
    entries: list[ArchiveEntry] = []
    for block in _parse_kv_blocks(result.stdout, ":"):
        name = block.get("Name")
        size = block.get("Size")
        if name is None or size is None or block.get("Type") != "File":
            continue
        try:
            size_bytes = int(size)
        except ValueError:
            return None
        # "CRC32" is the whole file's. A volume the file does not END in
        # prints "Pack-CRC32" instead - the checksum of its own fragment,
        # which is not the file's and is deliberately not read here.
        entries.append(ArchiveEntry(name, size_bytes, _crc_field(block.get("CRC32"), size_bytes)))
    return entries



@dataclass(frozen=True)
class RarVolumeEntry:
    """One file as ONE volume of a RAR set lists it, with what that volume
    says about where the file's data runs.

    `unrar lt` prints a file split across volumes with a `Ratio` of `-->`
    in the volume it starts in, `<->` in every volume it runs straight
    through, and `<--` in the one it ends in - measured on a set built
    with `rar -v`, and on the real `Frostcraft … The_Tithe` pair, whose
    `Fusilier-PoseA.stl` is `-->` at the end of volume 1 and `<--` at the
    start of volume 2 with the same size and mtime."""

    name: str
    size_bytes: int
    mtime: str
    #: Its data continues from the previous volume.
    continued: bool
    #: Its data continues in the next volume.
    continues: bool


def list_rar_volume_entries(volume: Path) -> list[RarVolumeEntry] | None:
    """Every file one RAR volume lists, in its order, with its split marks.
    None when the volume cannot be listed to its end - a volume still
    arriving included (_refuse_if_truncated), which is never the proof of
    anything."""
    result = _refuse_if_truncated(_run([UNRAR_BIN, "lt", NO_PASSWORD_UNRAR, str(volume)]))
    if not result.success:
        return None
    entries: list[RarVolumeEntry] = []
    for block in _parse_kv_blocks(result.stdout, ":"):
        name, size = block.get("Name"), block.get("Size")
        if name is None or size is None or block.get("Type") != "File":
            continue
        try:
            size_bytes = int(size)
        except ValueError:
            return None
        ratio = block.get("Ratio", "")
        entries.append(
            RarVolumeEntry(
                name=name,
                size_bytes=size_bytes,
                mtime=block.get("mtime", ""),
                continued=ratio in ("<--", "<->"),
                continues=ratio in ("-->", "<->"),
            )
        )
    return entries

def list_rar_multivolume_contents(parts: list[Path]) -> list[ArchiveEntry] | None:
    """Real RAR multi-volume behavior (confirmed against a real set of 9
    volumes): unlike a genuine single-file archive, a RAR volume's own
    `unrar lt` listing only reports the files whose header lies IN THAT
    VOLUME - it does not span into sibling volumes the way `unrar
    x`/`unrar t` do. Listing part 1 alone reported 88 of the set's real
    274 files (1.85 of the true 16.30 GB uncompressed) - the other 186
    files' headers live in parts 2-9. This is a listing-only quirk: real
    extraction was never affected, since `unrar x` genuinely does span
    all volumes.

    The true complete listing is the union of every volume's own listing,
    deduped by name. A file whose data spans a volume boundary is listed
    in EVERY volume it touches, and only the volume it ends in carries
    its CRC32; the others carry the CRC of their own fragment, as
    `Pack-CRC32`. Measured on the real 3-volume "Marmots Factory 12-2025
    - The Pine Hills" set: `Mossbank_Ogre_03_50mm_Base.stl` shows
    `Pack-CRC32 5DBCD153` in part 1 and `CRC32 3FB34DC0` in part 2, and
    the file extracted from the set has CRC32 3FB34DC0. So the CRC is
    taken from whichever volume states one. This docstring used to say
    such a file has one header, in the volume it starts in; deduping by
    name had been hiding the second. Returns None if ANY volume fails to
    list, same "don't half-trust a partial result" fallback contract as
    list_rar_contents itself - this is specifically NOT needed for
    SEVEN_Z_NATIVE multi-volume archives: confirmed real
    (test_estimate_exact_for_real_multipart_seven_z) that 7z's own split
    format's central directory is fully readable from volume 1 alone.
    """
    seen: dict[str, ArchiveEntry] = {}
    for part in parts:
        entries = list_rar_contents(part)
        if entries is None:
            return None
        for entry in entries:
            if entry.relative_path not in seen or entry.crc32 is not None:
                seen[entry.relative_path] = entry
    return list(seen.values())


# 7-Zip's own words when a spanned set's final volume is absent. Matched
# rather than inferred from the exit code, because the exit code alone
# says only "something went wrong" and this is the one thing that is
# allowed to have gone wrong.
_MISSING_VOLUME_LINE = re.compile(r"^\s*(ERROR\s*[:=]\s*)?Missing volume\b", re.IGNORECASE | re.MULTILINE)
_ERROR_LINE = re.compile(r"^\s*ERROR\b.*$", re.IGNORECASE | re.MULTILINE)


# unrar's and 7-Zip's words for a volume that is not there at all -
# `Cannot find volume X.part4.rar` (unrar, exit 6) and `Missing volume :
# X.z03` (7-Zip). Neither is damage: the bytes were never here.
# execution/dispatch.py refuses to read a failure carrying one of them
# as a partial extraction, because a partial accept deletes the volumes
# that ARE here.
_A_VOLUME_IS_MISSING = re.compile(r"Cannot find volume|Missing volume", re.IGNORECASE)


#: unrar's exit code when a file's data did not match its checksum, and
#: nothing worse happened. 11 is a wrong password, 5 a failed write, 6 a
#: volume it could not open.
UNRAR_CHECKSUM_FAILED = 3


def a_volume_is_missing(result: ExtractResult) -> bool:
    """Whether the tool said a volume of the set was not there."""
    return bool(_A_VOLUME_IS_MISSING.search(f"{result.stdout}\n{result.stderr}"))


def _failed_only_for_a_missing_volume(result: ExtractResult) -> bool:
    """True when every error 7-Zip reported is a missing volume.

    A listing that exits non-zero is normally worthless to the partial-
    extraction path, whose safety valve is "no listing means no partial"
    - a guess about what SHOULD be in an archive is the one thing that
    cannot be guessed. A spanned set missing its final volume is the
    understood exception: 7-Zip enumerates the whole set anyway (201
    entries out of the real `All_Undead_Army_75mm.z01`, whose `.zip` has
    been gone for years) and says exactly why it is unhappy. If it says
    anything else as well, this refuses and the valve holds.
    """
    if result.timed_out:
        return False
    combined = f"{result.stdout}\n{result.stderr}"
    errors = _ERROR_LINE.findall(combined)
    return bool(errors) and all(_MISSING_VOLUME_LINE.match(line) for line in errors)


def list_7z_contents(archive: Path, *, tolerate_missing_volume: bool = False) -> list[ArchiveEntry] | None:
    result = _run([SEVEN_Z_BIN, "l", "-slt", NO_PASSWORD_7Z, str(archive)])
    if not result.success and not (tolerate_missing_volume and _failed_only_for_a_missing_volume(result)):
        return None
    entries: list[ArchiveEntry] = []
    for block in _parse_kv_blocks(result.stdout, "="):
        path = block.get("Path")
        size = block.get("Size")
        attributes = block.get("Attributes")
        if path is None or size is None or attributes is None:
            # Not a real file/dir entry - every real entry always carries
            # an Attributes field. Without this check, a multi-volume
            # (split) archive's extra "Path = <name> / Size = <total>"
            # container-summary sub-block (real 7z output, confirmed via
            # `7z l -slt` on a real split archive) would be misread as a
            # phantom entry - it has Path+Size but no Attributes, same as
            # the ordinary single-archive preamble block this originally
            # guarded against.
            continue
        if attributes.startswith("D"):
            continue  # directory entry
        try:
            size_bytes = int(size)
        except ValueError:
            return None
        entries.append(ArchiveEntry(path, size_bytes, _crc_field(block.get("CRC"), size_bytes)))
    return entries


def needs_password(archive: Path, ext: str) -> bool:
    """Whether this archive is encrypted, asked only of one that has
    already failed to be read.

    An encrypted archive is not an unfinished download, and saying so is
    the whole point: "the archive has no readable end - it stops early"
    sends the operator to look for a missing volume that does not exist.

    A zip is answered without running anything - the encryption flag is
    in each entry's own header, which is why a zip's NAMES list fine and
    only its contents do not. The other two are asked with the same
    listing that just failed, which for an encrypted archive comes back
    in milliseconds.
    """
    ext = ext.lower().lstrip(".")
    if ext == "zip":
        try:
            with zipfile.ZipFile(archive) as zf:
                return any(info.flag_bits & 0x1 for info in zf.infolist())
        except (zipfile.BadZipFile, OSError):
            return False
    if ext == "rar":
        cmd = [UNRAR_BIN, "lt", NO_PASSWORD_UNRAR, str(archive)]
    elif ext == "7z":
        cmd = [SEVEN_Z_BIN, "l", "-slt", NO_PASSWORD_7Z, str(archive)]
    else:
        return False
    return _run(cmd, _PASSWORD_PROBE_TIMEOUT_SECONDS).password_protected


def list_archive_contents(archive: Path, ext: str) -> list[ArchiveEntry] | None:
    if ext == "zip":
        return list_zip_contents(archive)
    if ext == "rar":
        return list_rar_contents(archive)
    if ext == "7z":
        return list_7z_contents(archive)
    return None


def extract_single_entry(archive: Path, ext: str, entry_name: str, dest_dir: Path) -> Path | None:
    """Extracts exactly one named entry (the internal path, as returned
    by list_*_contents) out of `archive` into dest_dir, without
    extracting anything else. Used for an archive-within-an-archive:
    both real nested-archive extraction and dry-run recursive exact
    sizing pull just the one inner archive out this way, rather than
    extracting the whole outer archive.

    Confirmed against real nested archives: all three tools land the
    entry at dest_dir/entry_name, preserving whatever internal subfolder
    path the entry has - never a flat basename-only path. Returns None
    on any failure (corrupt archive, missing entry, tool error) - never
    raises, same contract as list_*_contents.
    """
    if ext == "zip":
        try:
            with zipfile.ZipFile(archive) as zf:
                return Path(zf.extract(entry_name, dest_dir))
        except (zipfile.BadZipFile, OSError, KeyError):
            return None
    if ext == "rar":
        result = _run([UNRAR_BIN, "x", "-o+", "-y", NO_PASSWORD_UNRAR, str(archive), entry_name, f"{dest_dir}/"])
        extracted = dest_dir / entry_name
        return extracted if result.success and extracted.is_file() else None
    if ext == "7z":
        result = _run([SEVEN_Z_BIN, "x", f"-o{dest_dir}", "-y", NO_PASSWORD_7Z, str(archive), entry_name])
        extracted = dest_dir / entry_name
        return extracted if result.success and extracted.is_file() else None
    return None
