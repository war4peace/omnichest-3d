"""The share a library is on, as the computers with a helper open it.

The server knows a library by its own path,
`/mnt/nas/3DPrinting/Models`, which says nothing a desktop could open.
An admin gives each library the address of its share,
`smb://tower/Software`, on Admin → Settings; every helper is sent it,
and the Linux helper's *Open the share* asks the desktop to open it.
Only a server and a share: the helper finds the library's folder inside
the share itself, as it does in any share already open.

The server's own mount table can suggest one: a CIFS mount names its
share, and an NFS mount of an Unraid user share, `<server>:/mnt/user/
<share>`, names it too, since Unraid gives a user share the same name
over SMB. So does a folder a container on Unraid maps from a user share:
its mount is Unraid's share filesystem, `fuse.shfs`, and its root inside
it begins with the share, as in `/Software/3DPrinting/Models`. That
names no server, which is the computer the container runs on: the
address a browser or a helper reached the tool at names it. It is a
suggestion only, saved when the admin presses *Use it*: the desktops may
know the server by a name where this server mounts it by its address.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

#: How the address is stored and shown, whichever spelling was typed.
SCHEME = "smb://"

#: A server's name or IPv4 address: what a desktop's address bar takes
#: after smb://. A user name, a port or an IPv6 address is not one.
_SERVER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")

#: SMB's own limit on a share's name.
MAX_SHARE = 80

#: What a share's name cannot hold: a separator, or what Windows and
#: Samba refuse in one.
_NOT_IN_A_SHARE = set('/\\:*?"<>|')

EXAMPLE = "smb://tower/Software"


class AddressRefused(ValueError):
    """An address the page will not take, with the reason in the message,
    shown under the box it was typed into."""


def parse(text: str) -> str | None:
    """The address as stored, `smb://server/share`, from any of three
    spellings - `smb://tower/Software`, `//tower/Software`,
    `\\\\tower\\Software` - or None for an empty box, which clears it.
    Raises AddressRefused with a sentence for anything else."""
    typed = str(text).strip()
    if not typed:
        return None
    if typed[: len(SCHEME)].lower() == SCHEME:
        rest = typed[len(SCHEME) :]
    elif typed.startswith("//") or typed.startswith("\\\\"):
        rest = typed[2:]
    else:
        raise AddressRefused(f"A share's address looks like {EXAMPLE}.")
    parts = re.split(r"[/\\]", rest)
    # One separator may end it: smb://tower/Software/ is the share too.
    if len(parts) == 3 and parts[2] == "":
        parts = parts[:2]
    if len(parts) < 2 or not parts[0] or not parts[1]:
        raise AddressRefused(f"A share's address names a server and a share, such as {EXAMPLE}.")
    server, share = parts[0], parts[1]
    if "@" in server:
        raise AddressRefused("Leave the user name out: each computer's own sign-in says who opens it.")
    if ":" in server:
        raise AddressRefused(f"Leave the port out: {SCHEME}server/share.")
    if not _SERVER.fullmatch(server):
        raise AddressRefused(f"{server} is not a server's name or address.")
    if len(parts) > 2:
        raise AddressRefused(
            "Just the server and the share: the helper finds the library's folder inside the share itself."
        )
    if len(share) > MAX_SHARE:
        raise AddressRefused(f"A share's name is at most {MAX_SHARE} characters.")
    if any(ch in _NOT_IN_A_SHARE or ord(ch) < 32 for ch in share):
        raise AddressRefused(f"{share} is not a share's name.")
    return f"{SCHEME}{server}/{share}"


def server_of(address: str) -> str:
    """The server an address as stored names, in lower case: SMB tells no
    case apart."""
    return address.removeprefix(SCHEME).split("/", 1)[0].lower()


def on_server(address: str, server: str) -> str:
    """The same share on `server`: another name for the same machine."""
    return f"{SCHEME}{server}/{address.removeprefix(SCHEME).split('/', 1)[1]}"


# --- a suggestion from this server's own mount ----------------------------

_MOUNTINFO = Path("/proc/self/mountinfo")

#: The filesystems that are a network share mounted by the kernel.
_SMB = {"cifs", "smb3"}
_NFS = {"nfs", "nfs4"}

#: Unraid exports a user share at /mnt/user/<share>, which is its SMB
#: share's name too.
_UNRAID_USER_SHARE = re.compile(r"/mnt/user/([^/]+)(?:/.*)?")

#: Unraid's user shares, the filesystem at /mnt/user, as a container's
#: mapped folder of one shows it.
_UNRAID_SHARES = "fuse.shfs"


def _unescaped(field: str) -> str:
    """A mountinfo path, whose space, tab, newline and backslash are
    written as octal escapes."""
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), field)


def _mounts(text: str) -> list[tuple[str, str, str, str]]:
    """(mount point, filesystem type, source, root) for each line of
    /proc/self/mountinfo (proc(5)): the root is the fourth field, the
    folder of its filesystem a mount shows, which a container's mapped
    folder sets; the point is the fifth; and the type and source follow
    the "-" that ends the optional fields."""
    mounts = []
    for line in text.splitlines():
        fields = line.split(" ")
        try:
            dash = fields.index("-", 6)
        except ValueError:
            continue
        if len(fields) < dash + 3:
            continue
        mounts.append(
            (_unescaped(fields[4]), fields[dash + 1], _unescaped(fields[dash + 2]), _unescaped(fields[3]))
        )
    return mounts


def _read_mountinfo() -> str | None:
    try:
        return _MOUNTINFO.read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        return None


def _holding(path: Path | str, mountinfo: str) -> tuple[str, str, str, str] | None:
    """The deepest mount holding `path`, as configured, not resolved:
    resolving would touch the share, and the Settings page asks for every
    library each time it is drawn."""
    real = os.path.abspath(path)
    best: tuple[str, str, str, str] | None = None
    for mount in _mounts(mountinfo):
        point = mount[0]
        inside = real == point or real.startswith(point.rstrip("/") + "/")
        if inside and (best is None or len(point) > len(best[0])):
            best = mount
    return best


def one_mount(one: Path | str, other: Path | str) -> bool:
    """Whether both paths are below one mount point, so that a rename can
    take a folder from the one to the other: across two, Linux refuses it,
    even where one disk is mounted twice. False where nobody can tell."""
    mountinfo = _read_mountinfo()
    if mountinfo is None:
        return False
    first = _holding(one, mountinfo)
    return first is not None and first == _holding(other, mountinfo)


def _unraid_share(path: Path | str, point: str, root: str) -> str | None:
    """The Unraid user share a folder in a mount of Unraid's share
    filesystem is in: the first folder of where it sits in that
    filesystem, the mount's root followed by its place below the mount
    point. A whole /mnt/user mapped as one folder has the root /."""
    below = os.path.relpath(os.path.abspath(path), point)
    inside = Path(root) / ("" if below == "." else below)
    parts = inside.parts
    return parts[1] if len(parts) > 1 else None


def from_source(fstype: str, source: str) -> str | None:
    """The address a share mounted from `source` has, where the source
    says it: a CIFS mount's //server/share, or an NFS mount of an Unraid
    user share. None for anything else."""
    if fstype in _SMB:
        parts = source.split("/")
        if len(parts) < 4 or parts[0] or parts[1]:
            return None
        try:
            return parse(f"//{parts[2]}/{parts[3]}")
        except AddressRefused:
            return None
    if fstype in _NFS:
        server, colon, export = source.rpartition(":")
        match = _UNRAID_USER_SHARE.fullmatch(export)
        if not colon or not server or match is None:
            return None
        try:
            return parse(f"{SCHEME}{server}/{match.group(1)}")
        except AddressRefused:
            return None
    return None


def suggested(path: Path | str, mountinfo: str | None = None, *, host: str | None = None) -> str | None:
    """The address this server's own mount suggests for a library at
    `path`: that of the deepest mount holding it, when it is a share whose
    source names one, or a container's folder mapped from an Unraid user
    share, which is on `host`, the name the tool was reached by. None when
    the mount table cannot be read, or the library is on a local disk, or
    in a mapped folder with no `host` to name its server."""
    if mountinfo is None:
        mountinfo = _read_mountinfo()
        if mountinfo is None:
            return None
    best = _holding(path, mountinfo)
    if best is None:
        return None
    point, fstype, source, root = best
    if fstype == _UNRAID_SHARES:
        share = _unraid_share(path, point, root)
        if share is None or not host:
            return None
        try:
            return parse(f"{SCHEME}{host}/{share}")
        except AddressRefused:
            return None
    return from_source(fstype, source)


#: Filesystems whose files are another computer's, which tells Linux here
#: nothing of a change made there: network shares, and the folders a
#: virtual machine is given by the computer it runs on.
_ELSEWHERE = _SMB | _NFS | {
    "9p", "afs", "ceph", "virtiofs", "vboxsf",
    "fuse.ceph", "fuse.glusterfs", "fuse.rclone", "fuse.sshfs", "fuse.vmhgfs-fuse",
}


def mounted_in(folder: str, mountinfo: str | None = None) -> list[str]:
    """The mounts at `folder` and under it, by path: a container's
    /libraries, mapped whole or a share at a time."""
    if mountinfo is None:
        mountinfo = _read_mountinfo() or ""
    under = folder.rstrip("/") + "/"
    return sorted({mount[0] for mount in _mounts(mountinfo) if mount[0] == folder or mount[0].startswith(under)})


#: Filesystems the kernel makes, which hold nobody's files, and the
#: container's own.
_NO_FILES = {
    "autofs", "binfmt_misc", "bpf", "cgroup", "cgroup2", "configfs", "debugfs", "devpts", "devtmpfs", "efivarfs",
    "fusectl", "hugetlbfs", "mqueue", "nsfs", "overlay", "proc", "pstore", "ramfs", "rpc_pipefs", "securityfs",
    "squashfs", "sysfs", "tmpfs", "tracefs",
}
#: Folders of the system itself, where Docker maps files of its own.
_THE_SYSTEMS = ("/boot", "/dev", "/etc", "/proc", "/run", "/sys")


def mapped_folders(mountinfo: str | None = None) -> list[str]:
    """Every folder that is a mount of its own and may hold a person's
    files, by path: in a container, what its template maps."""
    if mountinfo is None:
        mountinfo = _read_mountinfo() or ""
    return sorted(
        {
            point
            for point, fstype, _source, _root in _mounts(mountinfo)
            if point != "/"
            and fstype not in _NO_FILES
            and not any(point == own or point.startswith(own + "/") for own in _THE_SYSTEMS)
        }
    )


def on_another_computer(path: Path | str, mountinfo: str | None = None) -> bool:
    """Whether the files at `path` are on another computer, by the
    filesystem the mount table names: what changes there is not told of
    here. An Unraid user share in a container is on this one. False when
    the mount table cannot be read."""
    if mountinfo is None:
        mountinfo = _read_mountinfo()
        if mountinfo is None:
            return False
    best = _holding(path, mountinfo)
    return best is not None and best[1] in _ELSEWHERE


# --- a folder inside a container -------------------------------------------

#: The files Docker and Podman put in every container they start.
_CONTAINER_MARKS = (Path("/.dockerenv"), Path("/run/.containerenv"))


def in_a_container() -> bool:
    """Whether this server runs in a container."""
    return any(mark.exists() for mark in _CONTAINER_MARKS)


def inside_no_mapping(path: Path | str, mountinfo: str | None = None) -> bool:
    """Whether `path`, in a container, is in the container itself rather
    than in a folder the template maps: the deepest mount holding it is the
    container's own root. What is written there is gone at the next update.
    Never outside a container, where the system disk is a place a library
    may be."""
    if not in_a_container():
        return False
    if mountinfo is None:
        mountinfo = _read_mountinfo()
        if mountinfo is None:
            return False
    best = _holding(path, mountinfo)
    return best is not None and best[0] == "/"
