"""Filler-character normalization (naming rule 2), generated-timestamp
stripping (naming rule 7), emoji/emoticon stripping (naming rule 8),
trailing "stl"/"stls" suffix stripping (naming rule 9), embedded
archive-format-word stripping (naming rule 10), duplicated-title
collapsing (naming rule 11), trailing Windows-duplicate "(N)"
suffix stripping (naming rule 12), trailing upload-id stripping (naming
rule 13), and re-capitalizing a name that is shouted throughout (naming
rule 14) - architecture.md, "Naming".

`pack_key` at the bottom is the one place those rules are composed, and
composed WITH rule 3 (marketing strings), which lives in
marketing_strings.py because it needs a database the others do not.
Everything that has to turn a human-supplied name into a folder name or
into something comparable goes through it.

**Each rule can be switched off** (`NameRule`), for renaming the packs of a
library that was organised by hand. A download always gets every rule. That is
why every rule here works with the others off: a removal leaves one separator
rather than relying on rule 2 to tidy up after it, the trailing rules take
whatever separator stands before them, and rule 14 finds words between any of
them. With every rule on, all of that comes to what the chain did when rule 2
ran first and turned every separator into a space, except the hyphens Smart
hyphen adjustment keeps: a spaced " - ", and one between two digits
(smart_hyphens), which an underscore there becomes (fillers_to_spaces).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from functools import cache

from omnichest3d.constants import ARCHIVE_EXTS, FILLER_CHARS
from omnichest3d.naming.marketing_strings import MarketingStringDB
from omnichest3d.naming.windows import windows_repair


class NameRule(StrEnum):
    """The switches, in the order the chain applies them.

    Rule 2 is three of them: a hand-organized library uses a hyphen on
    purpose (`Maker - Title`, `Stubby-Doe`) far more often than an
    underscore, so the two are decided apart, and so is the tidying of
    stray whitespace, which neither of them is. The values are what a
    library's chosen switches are stored as.
    """

    CREATOR_TAGS = "creator_tags"  # rule 3
    TIMESTAMPS = "timestamps"  # rule 7
    EMOJI = "emoji"  # rule 8
    UNDERSCORES = "underscores"  # rule 2: "_" and "+"
    HYPHENS = "hyphens"  # rule 2: "-"
    SPACES = "spaces"  # rule 2: doubled, leading and trailing whitespace
    ARCHIVE_WORDS = "archive_words"  # rule 10
    TITLE_TWICE = "title_twice"  # rule 11
    STL_SUFFIX = "stl_suffix"  # rule 9
    COPY_NUMBER = "copy_number"  # rule 12
    UPLOAD_ID = "upload_id"  # rule 13
    SHOUTED = "shouted"  # rule 14


#: What a download gets, and what `pack_key` applies unless told otherwise.
EVERY_RULE: frozenset[NameRule] = frozenset(NameRule)

#: What separates the words of a name: whitespace and the three filler
#: characters. A character class body, for the patterns below.
_SEPARATORS = r"\s" + re.escape("".join(FILLER_CHARS))

#: Where a removal took text out, until `_close_removals` decides what is
#: left there. NUL, because no file name can hold one.
_REMOVED = "\0"

_REMOVAL_RUN_RE = re.compile(f"[{_SEPARATORS}{_REMOVED}]*{_REMOVED}[{_SEPARATORS}{_REMOVED}]*")


def _close_removals(name: str, *, alone: str) -> str:
    """What text taken out of a name leaves behind: one separator.

    The removed text and the separators around it become a space if one
    of them was a space, otherwise the first of them, and nothing at
    either end of the name: `Deep_Gnomes_@tridrob` becomes `Deep_Gnomes`,
    and `Foo_20230619T082824Z_Bar` with its underscores kept becomes
    `Foo_Bar`.
    With no separator around it at all, `alone` is left: what
    the rule left there before this existed (nothing for rules 3, 7 and
    8, a space for rule 10), so a download's name does not move.

    Measured on a library of 1.2 million files with the separator
    switches off: 48 of the 87 names the removals change would otherwise
    keep a doubled or trailing separator.
    """

    def leave(match: re.Match[str]) -> str:
        if match.start() == 0 or match.end() == len(name):
            return ""
        separators = [ch for ch in match.group() if ch != _REMOVED]
        if any(ch.isspace() for ch in separators):
            return " "
        return separators[0] if separators else alone

    return _REMOVAL_RUN_RE.sub(leave, name)


# ISO-8601 basic combined date-time, e.g. "20250105T221125Z" (some export
# tools stamp one onto a generated filename). Unlike marketing-string
# creator handles (rule 3), this doesn't need an admin-curated database to
# grow - the format is fixed and structurally unambiguous (8 digits, "T",
# 6 digits, optional "Z"), so a real occurrence anywhere in a name is safe
# to detect and remove directly.
#
# A `-001` straight after it goes with it: Google Drive names a folder it
# zips for download `<name>-<timestamp>-001.zip`, and a download in one
# part says nothing with its number. A larger folder comes as several
# zips, `-001`, `-002`, `-003`, each a complete zip holding part of the
# files, and from `-002` on the number is what tells the parts apart, so
# it stays: taken too, the parts would all want one folder. Part 1 of a
# set loses its `-001` with the rest: `X` beside `X-002`, which is better
# than a clash.
_GENERATED_TIMESTAMP_RE = re.compile(r"\d{8}T\d{6}Z?(?:[-_]001(?!\d))?")

# Emoji/emoticon ranges. No third-party dependency (stdlib re has no
# \p{Emoji} property class - that needs the "regex" package), so this is
# a hand-picked set of the actual emoji-bearing Unicode blocks: symbols &
# pictographs, transport, supplemental symbols/pictographs, symbols and
# pictographs extended-A, chess symbols (U+1F300-1FAFF), misc symbols and
# dingbats (U+2600-27BF), regional-indicator flag letters
# (U+1F1E6-1F1FF), emoji skin-tone modifiers (U+1F3FB-1F3FF, a subset of
# the first range already), plus the variation selector-16 and
# zero-width joiner used to render/compose emoji (U+FE0F, U+200D).
_EMOJI_RE = re.compile(
    "["
    "\U0001F1E6-\U0001F1FF"
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0000FE0F"
    "\U0000200D"
    "]+"
)


def strip_generated_timestamps(name: str, *, replacement: str = "") -> tuple[str, list[str]]:
    """Returns (name with timestamps removed, list of the literal
    timestamp substrings that matched, each with Google Drive's `-001`
    after it if there was one). Leftover separators (e.g. the
    underscore before "_20250105T221125Z") are left for the caller:
    `pack_key` marks the spot with `replacement` and closes it.
    """
    found = _GENERATED_TIMESTAMP_RE.findall(name)
    return _GENERATED_TIMESTAMP_RE.sub(replacement, name), found


def strip_emoji(name: str, *, replacement: str = "") -> tuple[str, list[str]]:
    """Returns (name with emoji/emoticons removed, list of the matched
    runs). Emoji in extracted-folder names cause real cross-platform
    problems (surrogate-pair/4-byte-UTF-8 handling varies across
    filesystems, shells, and archive/zip tools), so they're stripped
    unconditionally rather than merely flagged. Leftover whitespace is
    left for the caller, as in strip_generated_timestamps.
    """
    found = _EMOJI_RE.findall(name)
    return _EMOJI_RE.sub(replacement, name), found


@cache
def _separator_run_re(characters: str) -> re.Pattern[str]:
    chars = re.escape(characters)
    return re.compile(rf"[\s{chars}]*[{chars}][\s{chars}]*")


# An underscore between two digits stays: it stands for what a file name
# cannot hold or a user would write as a hyphen, a scale (`1_10` for
# 1/10 or 1:10) or a date (`2022_09`), and `1 10` reads as neither. The
# "+" is not one of them.
_DIGIT_UNDERSCORES_RE = re.compile(r"(?<=\d)_+(?=\d)")


def fillers_to_spaces(name: str) -> str:
    """Rule 2's first switch: each "_" and "+" a space, but an underscore
    between two digits a hyphen, which the hyphen switch then keeps."""
    return separators_to_spaces(_DIGIT_UNDERSCORES_RE.sub("-", name), "_+")


def separators_to_spaces(name: str, characters: str) -> str:
    """Rule 2's character switches: each of `characters` becomes a space.

    A run of whitespace and those characters becomes ONE space, and
    nothing at either end of the name: `Caballeros del Zapatos_` is
    `Caballeros del Zapatos`, and `Harley+Donovans+-+Custom` with the
    hyphens kept is `Harley Donovans - Custom`. Whitespace elsewhere in
    the name is the third switch's (`collapse_whitespace`).
    """
    if not characters:
        return name
    return _separator_run_re(characters).sub(lambda m: "" if m.start() == 0 or m.end() == len(name) else " ", name)


# Rule 2's hyphen switch, "Smart hyphen adjustment": a hyphen JOINING two
# words is a space, as a slug writes one -
# `Sea-grub-destroyer-by-Mordike` - but a spaced ` - `, the way a library
# separates a maker from a title (`Some Maker - Alice`), stays, and so
# does a hyphen between two digits: names hold a date such as `2023-05`,
# a scale or a range (`(1-72)`, `Mark 46-47`). A hyphen between a
# separator and a word (`Tidal Forge- February`) is left as typed, and
# one at either end of the name, which joins nothing, goes. A word such
# as `Spider-Man` is a space too: typing those few back is less work than
# taking the hyphens out of the rest by hand.
_JOINING_HYPHENS_RE = re.compile(rf"(?<=[^{_SEPARATORS}])-+(?=[^{_SEPARATORS}])")
_END_HYPHENS_RE = re.compile(r"^[\s-]*-[\s-]*|[\s-]*-[\s-]*$")


def smart_hyphens(name: str) -> str:
    """Rule 2's hyphen switch: each run of hyphens joining two words a
    space, but between two digits; a run at either end of the name
    gone, with the whitespace around it."""
    name = _END_HYPHENS_RE.sub("", name)

    def joined(match: re.Match[str]) -> str:
        if name[match.start() - 1].isdigit() and name[match.end()].isdigit():
            return match.group(0)
        return " "

    return _JOINING_HYPHENS_RE.sub(joined, name)


def collapse_whitespace(name: str) -> str:
    """Rule 2's third switch: doubled, leading and trailing whitespace."""
    return " ".join(name.split())


# Matches only at the very end of the name, after a separator - many real
# archives are named like "portapenne_stls", and a library's folder like
# "Octopus_Basket_STLs". For a download rule 2 has already made that
# separator a space; with the underscores kept, it is still an underscore,
# and goes with the suffix either way.
_TRAILING_STL_SUFFIX_RE = re.compile(rf"[{_SEPARATORS}]+(stls?)$", re.IGNORECASE)


def strip_trailing_stl_suffix(name: str) -> tuple[str, list[str]]:
    """Returns (name with a trailing " stl"/" stls" removed, the separator
    before it too, and a list with the matched suffix if any). Runs AFTER
    rule 2 in the chain, not before like the other stripping rules in
    this module: a download's name ends in a real word only once its
    separators are spaces, and the order is kept for a library's names
    too, where it costs nothing.
    """
    match = _TRAILING_STL_SUFFIX_RE.search(name)
    if not match:
        return name, []
    return name[: match.start()], [match.group(1)]


# An optional literal "." plus one of the real archive extensions as a
# whole word, case-insensitive - matches both "Ca.zip" (attached, real
# dot) and a bare "rar" sitting mid-name with no dot (real examples:
# "1-6 Scale Rigborn Ca.zip - 1-6 Scale Rigborn Ca",
# "..._Pre_Supported_rar_..."). This is about a *second*, spurious
# occurrence of the format name baked into the title text itself - the
# real trailing extension is already gone by the time display_name
# exists (discovery/scanner.py's _stem_of()).
#
# "Whole word" is not `\b`: Python counts "_" as part of a word, so
# `Recruits_Bundle_ZIP` holds no word "ZIP" to `\b`. A download never
# noticed, since rule 2 has made every "_" a space by now; a library's
# name with its underscores kept would. So: no letter or digit on
# either side.
_ARCHIVE_FORMAT_WORD_RE = re.compile(
    r"\.?(?<![^\W_])(?:" + "|".join(re.escape(ext) for ext in sorted(ARCHIVE_EXTS)) + r")(?![^\W_])",
    re.IGNORECASE,
)


def strip_embedded_archive_format_words(name: str) -> tuple[str, list[str]]:
    """Returns (name with embedded "zip"/"rar"/"7z" occurrences removed,
    list of what matched). Runs before collapse_duplicated_title_suffix()
    - the two duplicated halves of a title are often only adjacent once
    this spurious format word sitting between/inside them is gone.

    What a removal leaves is one separator (`_close_removals`), and a
    space where there was none: `Ca.zip(Unzipped` is `Ca (Unzipped`.
    """
    found = _ARCHIVE_FORMAT_WORD_RE.findall(name)
    if not found:
        return name, []
    return _close_removals(_ARCHIVE_FORMAT_WORD_RE.sub(_REMOVED, name), alone=" "), found


# A split RAR's first volume, unpacked by hand into a folder of its own.
# `pack.part1.rar`, `pack.part2.rar` and the rest are unpacked into a
# folder named `pack.part1`, every later volume into it - so `.part1` in
# any capitals, at the end only: `.part2` on names no folder a set
# makes, and `.part10` is another number. And `.part01`, the first of a
# set of 10 or more volumes. A download is named from its set's base
# before any rule runs (discovery/multipart.py), so its name seldom
# holds one. The separators before it go with it, as with rules 9, 12
# and 13: `Foo_.part1` is `Foo`, where it was `Foo_`, which rule 2 had
# already made `Foo ` - a folder Windows cannot open.
_FIRST_VOLUME_RE = re.compile(rf"[{_SEPARATORS}]*(\.part0?1)(?=\s*$)", re.IGNORECASE)


def strip_first_volume_suffix(name: str) -> tuple[str, list[str]]:
    """Returns (name without a trailing `.part1` or `.part01` and the
    separators before it, a list with the suffix if any). Part of rule
    10, before the format words: `..._zip.part1` ends in a format word
    only once it is gone."""
    match = _FIRST_VOLUME_RE.search(name)
    if not match:
        return name, []
    return name[: match.start()] + name[match.end() :], [match.group(1)]


# Minimum number of repeated words required before collapsing - avoids
# treating one coincidental shared word (e.g. a title that happens to
# both start and end with "The") as a duplicated title.
_MIN_DEDUP_WORDS = 2

_WORD_RE = re.compile(r"\S+")
_TRAILING_SEPARATORS_RE = re.compile(rf"[{_SEPARATORS}]+$")

# A repeat that follows one of these words is the name's own sentence -
# `Mortal Karnat - Shao Karr from Mortal Karnat` says where Shao Karr is
# from - and not a title written twice. Cutting it left `... Shao Karr
# from`, worse than the name.
_JOINING_WORDS = frozenset(
    {"about", "and", "as", "at", "by", "for", "from", "in", "into", "of", "on", "or", "to", "versus", "vs", "with"}
)
_NOT_A_LETTER_RE = re.compile(r"[\W_]+")


def collapse_duplicated_title_suffix(name: str) -> tuple[str, list[str]]:
    """If name's last N words are an exact (case-insensitive) repeat of
    its first N words, for the largest such N (at least
    _MIN_DEDUP_WORDS), drops the trailing repeat and keeps everything
    before it - including any real content sitting between the two
    copies. Real example: "1_6_Scale_Rigborn_Cu3D_Pre_Supported_rar_
    1_6_Scale_Rigborn_Cu3D" (after filler-normalization and
    strip_embedded_archive_format_words) is "1 6 Scale Rigborn Cu3D Pre
    Supported 1 6 Scale Rigborn Cu3D" - "1 6 Scale Rigborn Cu3D" is
    both the first 5 and last 5 words, so this returns "1 6 Scale
    Rigborn Cu3D Pre Supported", keeping the meaningful "Pre Supported"
    in the middle rather than discarding it as part of a blanket
    dedup.

    A repeat after a joining word (`_JOINING_WORDS`: from, of, by...) is
    no repeat: `Shao Karr from Mortal Karnat` keeps its last two words.

    Words are what stands between whitespace. The name is cut where the
    repeat begins, so the rest of it keeps its spacing, and a separator
    left dangling at the cut goes too: `Henry Porter - Dibly - Henry
    Porter` with its hyphens kept is `Henry Porter - Dibly`.
    """
    words = list(_WORD_RE.finditer(name))
    half = len(words) // 2
    for n in range(half, _MIN_DEDUP_WORDS - 1, -1):
        if [w.group().lower() for w in words[:n]] != [w.group().lower() for w in words[-n:]]:
            continue
        before = words[len(words) - n - 1].group()
        if _NOT_A_LETTER_RE.sub("", before).lower() in _JOINING_WORDS:
            continue
        cut = words[len(words) - n].start()
        return _TRAILING_SEPARATORS_RE.sub("", name[:cut]), [name[cut:].strip()]
    return name, []


# A trailing "(N)" - Windows' auto-rename marker for "a folder/file with
# this exact name already existed here" (such as "Complete Tea
# Set (1)", "The Watcher - Gerald @vox_pro_3D (1)"). Anchored to the end
# only, so a legitimate parenthetical earlier in the name (e.g. "Henry
# Porter Wand Collection (+16 Wands!!) (1)") is untouched - only the
# trailing "(1)" is a Windows artifact, the inner one is real content.
_TRAILING_WINDOWS_DUPLICATE_SUFFIX_RE = re.compile(rf"[{_SEPARATORS}]*(\(\d+\))$")


def strip_trailing_windows_duplicate_suffix(name: str) -> tuple[str, list[str]]:
    """Returns (name with a trailing " (N)" removed, and whatever
    separator stood before it, and a list with the matched suffix if
    any). Same place in the chain as strip_trailing_stl_suffix, though
    the parentheses themselves are never filler characters, so this one
    isn't strictly order-dependent on rule 2 the way that one is.
    """
    match = _TRAILING_WINDOWS_DUPLICATE_SUFFIX_RE.search(name)
    if not match:
        return name, []
    return name[: match.start()], [match.group(1)]


# A trailing run of exactly ten lowercase hex characters: an upload id,
# not part of the title (naming rule 13).
#
# Anchored to the END, after a separator of any kind: the real names use
# `_`, `-` and a space (`Triceratops_f85c8126fe`,
# `otter-3d-model-07586860c2`). A download's has been made a space by
# rule 2; a library's name with its underscores kept still has the
# underscore, and loses it with the id.
#
# Ten is exact rather than a minimum, and the length is the whole safety
# margin. Measured over 12,009 real pack names: 17 matches, every one of
# them this convention, ZERO false positives. Widening it to "8 or more"
# would start matching the `207201485` and `290877855` style ids that
# really are part of a name.
_TRAILING_UPLOAD_HASH_RE = re.compile(rf"[{_SEPARATORS}]+([0-9a-f]{{10}})$")


def strip_trailing_upload_hash(name: str) -> tuple[str, list[str]]:
    """Returns (name with a trailing upload id removed, list with the id
    if there was one).

    Real, and named: STLFlix (stlflix.com) appends five random bytes as
    ten hex characters to every file its download platform serves, so
    `Triceratops_f85c8126fe.zip` becomes the pack `Triceratops
    f85c8126fe`.

    NOT a checksum, which was tested rather than assumed: md5, sha1,
    sha256 and blake2b of each of the six archives were computed in full
    and none contains its own suffix, nor does the CRC32. It is an
    identifier, so there is nothing in it to preserve.

    **This must only ever see a pack NAME.** The same ten-hex shape is
    everywhere inside packs for unrelated reasons - a Flickr filename is
    `<photo-id>_<10-hex secret>_o.jpg`, and `3dexport_rarity_stl_
    1577607999` is a Unix timestamp - which is 148 of the 1,185,027
    filenames in one library. None of them is a pack name, and none of
    them should be touched.

    Runs LAST in the chain, after rule 12, because the realistic
    combination is a hash with Windows' `(1)` appended *after* it on a
    re-download - so the `(1)` has to go first for this to see the hash
    at all. The mirror case, `stls` sitting immediately BEFORE a hash,
    would survive; it does not occur in either real library, and one
    ordering has to be chosen.
    """
    match = _TRAILING_UPLOAD_HASH_RE.search(name)
    if not match:
        return name, []
    return name[: match.start()], [match.group(1)]


# A temporary file's name as Ruby makes it (`Dir::Tmpname`): the name,
# the date, the server's process number and a random part in base 36 -
# `lantern-love20230328-68276-ut4asm`. A download site written in Ruby
# zips the download under it, and it would reach the folder's name.
#
# Everything after the name goes: a real date (19xx or 20xx), glued to
# the name or after a separator; a process number of any length (1 to 6
# digits in one library, `1` in the recent downloads, a server in a
# container); and 5 to 7 letters and digits - 7 at most from Ruby's
# 32-bit random number, 6 at most since newer Ruby versions, which the
# library's names follow by their dates. Any separators between, as the
# trailing rules take them (rule 2 may have run or not), and at the END
# only, so the copy number and a `.part1` go first. The date is exactly
# eight digits, so a digit before it stays (`r2d220200711-...` is
# `r2d2`). Measured over a library of 1.2 million files: 48 names, none
# other.
_TEMP_FILE_SUFFIX_RE = re.compile(
    rf"(?<=[^{_SEPARATORS}])[{_SEPARATORS}]*"
    r"((?:19|20)\d\d(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])"
    rf"[{_SEPARATORS}]+\d+[{_SEPARATORS}]+[0-9a-z]{{5,7}})$",
    re.IGNORECASE,
)


def strip_trailing_temp_file_suffix(name: str) -> tuple[str, list[str]]:
    """Returns (name without a temporary file's trailing date, process
    number and random part, the separator before them too; a list with
    them if any). Rule 13, before the ten hex characters."""
    match = _TEMP_FILE_SUFFIX_RE.search(name)
    if not match:
        return name, []
    return name[: match.start()], [match.group(1)]


# --- rule 14: a name that is shouted is said again in an ordinary voice ---

#: Vowels, including the accented ones real downloads are full of
#: (Portuguese, Spanish, Italian, Turkish). A word with none of them is
#: an initialism rather than a shouted word - TMNT, WH40K, PCPD, BTTF,
#: PNG, STL, D&D are all real names from the reference library, and
#: "Tmnt" is not an improvement on any of them.
_VOWELS = frozenset("AEIOUYÀÁÂÃÄÅÆÈÉÊËÌÍÎÏÒÓÔÕÖØÙÚÛÜÝİ")

#: The initialisms that DO contain a vowel, so the rule above cannot
#: find them. Deliberately short and deliberately code rather than a
#: database: the vowel and digit tests catch most of them by shape, and
#: this is the exception list, not the mechanism. The printing ones are
#: what a pack name actually says (an "AMS" is Bambu's filament changer,
#: and the real example this rule was written for is "(ONE PART, NO AMS,
#: ONE COLOR)"); AOT, PUBG and MWO are in the reference library today.
ACRONYMS = frozenset(
    {
        "ABS",
        "AMS",
        "AOT",
        "DIY",
        "DLP",
        "LCD",
        "LED",
        "LOTR",
        "MMU",
        "MSLA",
        "MWO",
        "NSFW",
        "PETG",
        "PLA",
        "PUBG",
        "SLA",
        "SLS",
        "TPU",
        "USB",
        "UV",
    }
)

#: Between two words: any run of separators, kept as it is.
_WORD_SEPARATOR_RE = re.compile(rf"([{_SEPARATORS}]+)")


def _is_shouted(name: str) -> bool:
    """Every cased letter in it is upper case, and there is at least one."""
    return name != name.lower() and name == name.upper()


def _recapitalized_word(word: str) -> str | None:
    """One word said in an ordinary voice, or None if it must not be.

    None rather than the word unchanged, because the caller needs to
    tell "this word stays shouted" (an initialism) from "this word
    cannot be lowered at all" (below), and the second one abandons the
    whole name.
    """
    if any(ch.isdigit() for ch in word):
        # A token mixing letters and digits is a model number, a version
        # or a droid - V3, WH40K, 3D, X23, R2-D2, 104TH. None of them is
        # a shouted word, and every one of them reads worse lowered.
        return word
    letters = [ch for ch in word if ch.isalpha()]
    if not letters:
        return word
    if not any(ch in _VOWELS for ch in letters):
        return word
    if word.strip("".join(ch for ch in word if not ch.isalnum())).upper() in ACRONYMS:
        return word
    if len(word.lower()) != len(word):
        # Turkish "İ" lowers to "i" plus a COMBINING DOT ABOVE, and "ẞ"
        # to "ss" - a folder name that grew a combining mark on the way
        # past is worse than one that is still shouted, as in "WİNTER
        # D&D TABLETOP MİNİATURE".
        return None
    first = next(index for index, ch in enumerate(word) if ch.isalpha())
    # Not str.capitalize(): it uppercases position 0, so "(ONE" becomes
    # "(one". The first LETTER is the one that carries the capital.
    return word[:first].lower() + word[first].upper() + word[first + 1 :].lower()


def recapitalize_shouted_name(name: str) -> tuple[str, bool]:
    """Returns (name, whether it was re-capitalized). Naming rule 14.

    A vendor who names an archive "ROPE_LANTERN_V3_CHESTNUTS+(ONE+PART,
    +NO+AMS,+ONE+COLOR)" has not said anything about the pack that "Rope
    Lantern V3 Chestnuts (One Part, No AMS, One Color)" does not, and a
    library of shouted folder names is harder to read than one that is
    not.

    ONLY A NAME THAT IS SHOUTED THROUGHOUT. "Popper and Olivia UEL
    WINNER" keeps its capitals exactly as they are: the upper case in it
    is a decision somebody made about part of the name, and this rule
    has no way to tell an emphasis it should keep from one it should
    not. The test is the whole name, which is also what makes the rule
    predictable - either every letter was shouted, or the name is left
    alone.

    Each word is lowered and its first LETTER capitalized, including
    "of", "the" and "no": these names are in a dozen languages, and a
    list of English function words to leave small would be wrong in
    eleven of them. What stays shouted is a word with a digit in it, a
    word with no vowel, and the vowel-bearing initialisms in ACRONYMS.

    A word ends at any separator, which stays as it was: a download's
    are all spaces by now, but a library's name with its underscores
    kept, `MCFD_SEASHORE_RESCUE_DISTRICT`, is four words and becomes
    `MCFD_Seashore_Rescue_District` rather than one word lowered whole.

    A word that cannot be lowered without growing a combining mark
    abandons the WHOLE name (see _recapitalized_word), so the result is
    never half-shouted.
    """
    if not _is_shouted(name):
        return name, False
    said: list[str] = []
    for index, part in enumerate(_WORD_SEPARATOR_RE.split(name)):
        if index % 2 or not part:
            # A separator, or the empty word before a leading one.
            said.append(part)
            continue
        ordinary = _recapitalized_word(part)
        if ordinary is None:
            return name, False
        said.append(ordinary)
    recapitalized = "".join(said)
    return recapitalized, recapitalized != name


#: Rounds of rules 10, 11, 9, 12 and 13 at most (`pack_key`). Each round
#: that changes the name takes text out of it, so the name settles long
#: before; the most a live name has needed is two.
_MAX_ROUNDS = 8

_KEY_SEPARATOR_RUN_RE = re.compile(r"[\s-]+")

#: What a folder name may not end in on Windows, which drops a trailing
#: space or dot from every path component it is given: over the share,
#: neither Explorer nor the helper could open `Foo ` or `Bar.`. The
#: chain's last step takes them off.
_WINDOWS_DROPS_RE = re.compile(r"[\s.]+$")


def _join_key(name: str) -> str:
    return _KEY_SEPARATOR_RUN_RE.sub(" ", name).strip().lower()


@dataclass(frozen=True)
class PackKey:
    """A pack name in the two forms the rest of the tool needs.

    `name` is what a folder is called. `key` is what two names are
    compared on. `notes` says what the chain took out, in the words the
    pre-check prints. `rules` are the switches that changed something, in
    the chain's order: what the renaming of a library's packs counts and
    shows (planning/pack_renames.py).
    """

    name: str
    key: str
    notes: tuple[str, ...]
    rules: tuple[NameRule, ...] = ()


def _rule_set(rules: Iterable[str]) -> frozenset[NameRule]:
    """The switches as NameRules, refusing a name that is none: a
    library's choice is read back from the database, and a misspelt
    switch silently doing nothing would be the worst way to find out."""
    return frozenset(NameRule(rule) for rule in rules)


def pack_key(
    name: str,
    marketing_db: MarketingStringDB,
    *,
    rules: Iterable[str] = EVERY_RULE,
    keep_leading_underscore: bool = False,
) -> PackKey:
    """THE naming chain: rules 3, 7, 8, 2, 10, 11, 9, 12, 13 and 14, in
    that order, applied once.

    Three callers need this and the order matters to all of them:
    planning/destination.py names the folder, execution/covers.py
    decides whether an image inside a pack is named after it, and
    discovery/scanner.py decides whether an image sitting beside an
    archive belongs to it. They were three copies of one ordering, two
    of them written out longhand, and the second copy's docstring
    already had to promise it would stay "the same calls in the same
    order" as the first - a promise no test could hold it to. A fourth,
    planning/pack_renames.py, renames packs already in a library with the
    switches its admin chose (`rules`).

    The order is not arbitrary and is why this cannot be a set of
    independent helpers a caller assembles:

      * rule 3 (marketing strings) runs FIRST, and rules 7 and 8 straight
        after it: each marks where it took text out, and the marks are
        closed into one separator each before rule 2 runs;
      * rule 10 (embedded "zip"/"rar"/"7z", and a first volume's
        trailing ".part1" before them) runs BEFORE rule 11, since the
        two halves of a duplicated title are usually only adjacent once
        the format word wedged between them is gone;
      * rules 9, 12 and 13 (trailing "stls", trailing "(N)", trailing
        upload id) run after rule 2 and take whatever separator stands
        before them, so "portapenne_stls" loses its suffix whether its
        underscore has been made a space or kept - and among those
        three, 13 runs after 12 so a re-downloaded `<name>_<id> (1)`
        loses both;
      * rules 10, 11, 9, 12 and 13 run again, in that order, until none
        of them changes the name: what one takes off the end can bare
        what an earlier one looks for - `The Examiner STL (1)` has its
        `STL` at the end only once rule 12 has run, and `Ice Cap -
        articulated-otter-print-in-place-ice-cap20220326-63-10zttar` its
        title twice once rule 13 has. No one order serves every pair, and
        a name the first round leaves as it is comes out the same. Each
        round takes text out, so it ends; 4 of the 14,915 live names
        needed a second;
      * rule 14 (a shouted name said again in an ordinary voice) runs
        after ALL of them, because its test is whether the name that
        will be KEPT is shouted. "PUMPKIN_V3_stls" is not shouted as it
        arrives - the suffix is lower case - and is shouted once rule 9
        has taken the suffix off, which is when it matters.

    `keep_leading_underscore` is for a pack already in a library: a
    leading `_` is how a folder is sorted first in every file manager
    (`_Pumpkins`, `_Keychains` - 13 in one library, and `_UNSORTED` is
    the tool's own), so it is set aside before the chain and put back
    after. A download's leading `_` goes, as before: it would make the
    folder look like one the tool manages.

    `key` is `name` lowercased, its hyphens and whitespace one space - a
    folder name is read by a person, a key is only ever a join key. A
    hyphen kept in a name (`X - Y`, `2023-05`, since the hyphen switch
    keeps them) is no difference to it: a sidecar called `X Y.jpg` still
    finds the archive `X+-+Y.zip`, and an image the cover of a folder
    named before then, as every key matched until then. With hyphens kept
    the key is the key they made.
    """
    on = _rule_set(rules)
    lead = ""
    if keep_leading_underscore:
        lead = name[: len(name) - len(name.lstrip("_"))]
        name = name[len(lead) :]
    changed: set[NameRule] = set()

    current = name
    matched: list[str] = []
    timestamps: list[str] = []
    emoji: list[str] = []
    if NameRule.CREATOR_TAGS in on:
        current, matched = marketing_db.strip(current, replacement=_REMOVED)
    if NameRule.TIMESTAMPS in on:
        current, timestamps = strip_generated_timestamps(current, replacement=_REMOVED)
    if NameRule.EMOJI in on:
        current, emoji = strip_emoji(current, replacement=_REMOVED)
    current = _close_removals(current, alone="")
    for rule, found in ((NameRule.CREATOR_TAGS, matched), (NameRule.TIMESTAMPS, timestamps), (NameRule.EMOJI, emoji)):
        if found:
            changed.add(rule)

    def apply(rule: NameRule, result: str) -> None:
        nonlocal current
        if result != current:
            changed.add(rule)
            current = result

    if NameRule.UNDERSCORES in on:
        apply(NameRule.UNDERSCORES, fillers_to_spaces(current))
    if NameRule.HYPHENS in on:
        apply(NameRule.HYPHENS, smart_hyphens(current))
    if NameRule.SPACES in on:
        apply(NameRule.SPACES, collapse_whitespace(current))

    first_volume: list[str] = []
    archive_words: list[str] = []
    dedup_removed: list[str] = []
    stl_suffix: list[str] = []
    windows_dup_suffix: list[str] = []
    temp_suffix: list[str] = []
    upload_hash: list[str] = []
    recapitalized = False
    for _ in range(_MAX_ROUNDS):
        before = current
        if NameRule.ARCHIVE_WORDS in on:
            result, found = strip_first_volume_suffix(current)
            first_volume += found
            result, found = strip_embedded_archive_format_words(result)
            archive_words += found
            apply(NameRule.ARCHIVE_WORDS, result)
        if NameRule.TITLE_TWICE in on:
            result, found = collapse_duplicated_title_suffix(current)
            dedup_removed += found
            apply(NameRule.TITLE_TWICE, result)
        if NameRule.STL_SUFFIX in on:
            result, found = strip_trailing_stl_suffix(current)
            stl_suffix += found
            apply(NameRule.STL_SUFFIX, result)
        if NameRule.COPY_NUMBER in on:
            result, found = strip_trailing_windows_duplicate_suffix(current)
            windows_dup_suffix += found
            apply(NameRule.COPY_NUMBER, result)
        if NameRule.UPLOAD_ID in on:
            result, found = strip_trailing_temp_file_suffix(current)
            temp_suffix += found
            result, found = strip_trailing_upload_hash(result)
            upload_hash += found
            apply(NameRule.UPLOAD_ID, result)
        if current == before:
            break
    if NameRule.SHOUTED in on:
        result, recapitalized = recapitalize_shouted_name(current)
        apply(NameRule.SHOUTED, result)
    # Not a switch: whichever rules ran, and none at all, a name that
    # ends in a space or a dot names a folder Windows cannot open. Take
    # it off, at the end of the chain, rather than hold the download for
    # a typed name.
    windows_end = _WINDOWS_DROPS_RE.search(current)
    if windows_end:
        current = current[: windows_end.start()]
    # Nor can it hold `? : < > " | *` or be a device's name: the one rule
    # a typed name is held to and the Windows-names page renames by
    # (naming/windows.py), as a repair.
    windows_notes: list[str] = []
    if current:
        current, windows_notes = windows_repair(current)
    folder_name = lead + current

    # What went from the name, in one sentence: a reader checks the name,
    # not which rule took what.
    removed = [
        *matched,
        *timestamps,
        *emoji,
        *first_volume,
        *archive_words,
        *dedup_removed,
        *stl_suffix,
        *windows_dup_suffix,
        *temp_suffix,
        *upload_hash,
        *([windows_end.group(0)] if windows_end else []),
    ]
    notes: list[str] = []
    if removed:
        notes.append(f"Removed from the name: {', '.join(f'“{part.strip() or part}”' for part in removed)}.")
    if recapitalized:
        notes.append("The whole name was in capitals, and now has ordinary ones.")
    notes.extend(windows_notes)

    return PackKey(
        name=folder_name,
        key=_join_key(folder_name),
        notes=tuple(notes),
        rules=tuple(rule for rule in NameRule if rule in changed),
    )
