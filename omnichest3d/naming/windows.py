"""The one definition of a name a Windows computer can hold, and the
repair that makes one.

The library is browsed from Windows over SMB and the helper opens a model
by its Windows path. A name holding a character Windows keeps, ending in a
space or a dot, or a device name such as `CON` cannot exist there: Samba
shows it under a mangled 8.3 name that neither Explorer's user nor the
helper can match. Three callers ask here: a name a person types is refused
by it (execution/library_moves.refuse_bad_component); a name inside a pack
is renamed by it on the share (execution/windows_names); and the naming
chain gives a download's folder a name it allows
(naming/sanitize.pack_key).

What each becomes: a trailing space or dot is taken off, `?` becomes `_`
and `:` becomes `-` - `?` stood in for a letter an archive's encoding
lost, `:` is a scale, `1:6` - any other character Windows cannot hold
becomes `_`, and a device name gets `_` after it.
"""

from __future__ import annotations

#: What a Windows computer cannot have in a file or folder name: the
#: backslash is Windows' path separator; the characters below 32 are
#: control characters.
WINDOWS_FORBIDDEN_CHARACTERS = frozenset('<>:"|?*\\') | frozenset(chr(code) for code in range(32))

#: Names Windows keeps for devices, whatever follows a dot: `CON` and
#: `con.stl` are both the console.
WINDOWS_RESERVED_NAMES = frozenset(
    ["CON", "PRN", "AUX", "NUL"] + [f"COM{n}" for n in range(1, 10)] + [f"LPT{n}" for n in range(1, 10)]
)

#: The two that say something of the name. Every other character Windows
#: cannot hold becomes `_`.
REPLACEMENTS = {"?": "_", ":": "-"}


def windows_name(name: str) -> str:
    """`name` as a Windows computer can hold it, or `name` itself when it
    already can."""
    return windows_repair(name)[0]


def windows_repair(name: str) -> tuple[str, list[str]]:
    """windows_name(), and what it changed, in the words a pre-check row
    prints: *"Changed for Windows: “?” became “_”."*"""
    changed: dict[str, str] = {}
    out = []
    for c in name:
        if c in WINDOWS_FORBIDDEN_CHARACTERS:
            changed.setdefault(c, REPLACEMENTS.get(c, "_"))
            out.append(REPLACEMENTS.get(c, "_"))
        else:
            out.append(c)
    replaced = "".join(out)
    trimmed = replaced.rstrip(" .") or "_"
    notes = []
    if changed:
        said = ", ".join(
            f"“{c}” became “{to}”" if c.isprintable() else f"a control character became “{to}”"
            for c, to in changed.items()
        )
        notes.append(f"Changed for Windows: {said}.")
    if trimmed != replaced:
        notes.append(f"Removed from the end, for Windows: “{replaced[len(trimmed):]}”.")
    stem, dot, rest = trimmed.partition(".")
    if stem.upper() in WINDOWS_RESERVED_NAMES:
        trimmed = f"{stem}_{dot}{rest}"
        notes.append(f"Windows keeps the name “{stem}” for a device, so “{stem}” became “{stem}_”.")
    return trimmed, notes
