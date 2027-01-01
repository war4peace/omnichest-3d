"""Searching the library: the filter clauses behind the pack list, the
facet counts above it, and the trigram index that makes a name search
cheap at target scale.

The one rule to keep in mind here is that the index NARROWS and the
`LIKE` still decides: every query keeps its original comparison over the
rows the index hands it, so a MATCH that matches too much costs
microseconds and one that matched too little would lose results.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass



from omnichest3d.library_db.checks import CORRUPTED_PACKS_SQL
from omnichest3d.library_db.common import _FTS_MIN_FRAGMENT, pack_size_sql, visible_to_viewers_sql
from omnichest3d.library_db.pack_moves import not_in_line_sql
from omnichest3d.library_db.prints import HIDDEN_PRINTS_SQL


@dataclass(frozen=True)
class FolderChild:
    """One sub-folder of the folder currently being looked at."""

    name: str
    #: Its path from the pack root, which is what `folder=` carries.
    path: str
    #: Everything BENEATH it, not just what it directly holds - a folder
    #: whose models are all one level further down would otherwise read
    #: as empty, and the number is there to say whether opening it is
    #: worth it.
    file_count: int


def folder_children(
    conn: sqlite3.Connection, pack_id: int, folder: str | None = None
) -> tuple[list[FolderChild], int]:
    """One level of a pack's folder tree: `(children, files_here)`.

    The folder block is navigation and not a list, because of what a
    list costs at real sizes. The biggest pack in the reference library
    holds 39,937 models in **3,679 folders**, so listing every folder is
    a second wall in front of the first one. One level at a time is 96
    links, and each of them narrows the pack by an order of magnitude.

    Grouped in Python, not in SQL, because SQLite has no `dirname` and
    writing one out of `substr`/`instr`/`replace` is something the next
    reader has to decode rather than read. One indexed column of one
    pack is a cheap scan, and only a full page render pays it - a chunk
    request never asks.
    """
    paths = conn.execute("SELECT relative_path FROM models WHERE pack_id = ?", (pack_id,))
    return children_of((path for (path,) in paths), folder)


def children_of(paths: Iterable[str], folder: str | None) -> tuple[list[FolderChild], int]:
    """One level of the folders of these files, each with how many of them are
    in it or below it, and how many are in `folder` itself."""
    prefix = f"{folder}/" if folder else ""
    counts: dict[str, int] = {}
    files_here = 0
    for path in paths:
        if not path.startswith(prefix):
            continue
        head, separator, _rest = path[len(prefix) :].partition("/")
        if separator:
            counts[head] = counts.get(head, 0) + 1
        else:
            files_here += 1
    children = [FolderChild(name, prefix + name, count) for name, count in sorted(counts.items())]
    return children, files_here


def path_filter_sql(name_terms: Sequence[str] | None, folder: str | None) -> tuple[str, list]:
    """The WHERE tail shared by the pack page's rows and its counts, of the
    models and of the documents (documents.py), so the number over the table
    and the table cannot disagree. `m` is the table of the files.

    A folder scopes to its whole SUBTREE, which is what makes it
    navigation: opening `Chaos` in the reference library's `_Warhammer`
    shows its 2,752 models and offers its own sub-folders, rather than
    showing the handful of files that happen to sit directly in it.
    Written as a `substr` prefix rather than `LIKE 'folder/%'` because
    LIKE is case-insensitive by default, and two folders differing only
    in case would merge into one.
    """
    conditions = "".join(" AND m.relative_path LIKE ? ESCAPE '\\'" for _ in name_terms or [])
    params: list = list(name_terms or [])
    if folder:
        prefix = folder + "/"
        conditions += " AND substr(m.relative_path, 1, ?) = ?"
        params += [len(prefix), prefix]
    return conditions, params


def count_models(
    conn: sqlite3.Connection,
    pack_id: int,
    name_terms: Sequence[str] | None = None,
    folder: str | None = None,
) -> int:
    """How many models the pack holds, or how many the current filter
    leaves. Its own query: the rows arrive a chunk at a time, so
    counting the ones on screen would count the chunk."""
    conditions, params = path_filter_sql(name_terms, folder)
    return conn.execute(
        f"SELECT COUNT(*) FROM models m WHERE m.pack_id = ?{conditions}", (pack_id, *params)
    ).fetchone()[0]


def list_models_with_marks(
    conn: sqlite3.Connection,
    pack_id: int,
    current_user_id: int,
    name_terms: Sequence[str] | None = None,
    folder: str | None = None,
    limit: int | None = None,
    offset: int = 0,
    *,
    include_hidden: bool = True,
) -> list[sqlite3.Row]:
    """The pack page's model rows, optionally narrowed by `name_terms` -
    LIKE patterns from webui/search_query.glob_to_like, ANDed - and by
    `folder`, the exact directory that holds them.

    Terms are matched against the whole relative path, folder included,
    because that is where the answer usually is: "NZ Cold Bay Infantry"
    files its poses in `Prone/`, `Stooped/` and `Upright/`, so
    `upright m60` is one term from the folder and one from the file name.

    `limit`/`offset` page it. The largest pack in the reference library
    holds 39,937 models, which rendered whole came to 76 MB and roughly a
    million DOM nodes - a browser tab that stops responding rather than a
    page that is slow.

    The `m.id` tiebreak is not needed for correctness - UNIQUE(pack_id,
    relative_path) already makes the order total - and is there so the
    rule reads the same as the pack list's, where it IS load-bearing.
    A paged order that is not total silently repeats and drops rows
    across chunk boundaries.

    The two marks are EXISTS columns, not joins. Marks are unique per
    (user, kind, model), and the wishlist is shared, so a join on it
    without a user_id returned a model once per account that had
    wishlisted it - more rows than count_models, a chunk with duplicates,
    and duplicate DOM ids on the page. Each EXISTS is one seek: the
    favorite by idx_user_marks_model, the wishlist by
    idx_user_marks_model_id.

    `include_hidden` is the caller's answer to "is this an admin?": a
    viewer's count of a model's prints leaves out those in hidden packs,
    which the Prints page does not list for one either.
    """
    shown_prints = "" if include_hidden else f" AND pjo.print_job_id NOT IN ({HIDDEN_PRINTS_SQL})"
    conditions, filter_params = path_filter_sql(name_terms, folder)
    window = ""
    window_params: list = []
    if limit is not None:
        window = " LIMIT ? OFFSET ?"
        window_params = [limit, offset]
    return conn.execute(
        f"""
        SELECT
            m.*,
            p.name AS printer_name,
            EXISTS(
                SELECT 1 FROM user_marks um
                WHERE um.model_id = m.id AND um.kind = 'favorite' AND um.user_id = ?
            ) AS favorited,
            EXISTS(
                SELECT 1 FROM user_marks um WHERE um.model_id = m.id AND um.kind = 'wishlist'
            ) AS wishlisted,
            th.model_id IS NOT NULL AS thumbnailed,
            -- When it was drawn, which the row puts in the picture's
            -- address.
            th.generated_at AS thumbnail_generated_at,
            -- What its file was found to be, when it was found
            -- corrupted: a seek
            -- of model_checks' primary key.
            mc.kind AS corrupted_kind,
            mc.detail AS corrupted_detail,
            -- What the print archive says this model was on a plate
            -- for. A correlated count rather than a join, so a model
            -- printed three times stays one row; answered out of
            -- idx_print_job_objects_model, which is partial on exactly
            -- these rows.
            (SELECT COUNT(*) FROM print_job_objects pjo WHERE pjo.model_id = m.id{shown_prints})
                AS print_job_count
        FROM models m
        LEFT JOIN printers p ON p.id = m.printer_id
        -- `thumbnailed` lets the pack detail page render a placeholder
        -- instead of a broken <img> for a model that has no thumbnail.
        -- Not every model can have one: MODEL_EXTS includes formats,
        -- step and scad among them, that execution/thumbnailing.py
        -- does not render.
        LEFT JOIN thumbnails th ON th.model_id = m.id
        LEFT JOIN model_checks mc ON mc.model_id = m.id
        WHERE m.pack_id = ?{conditions}
        ORDER BY m.relative_path, m.id{window}
        """,
        (current_user_id, pack_id, *filter_params, *window_params),
    ).fetchall()


def pack_marks_for_user(conn: sqlite3.Connection, pack_id: int, user_id: int) -> tuple[bool, bool]:
    """Returns (favorited, wishlisted) for this pack (pack-level marks
    only - a favorite/wishlist on one of the pack's models doesn't
    count as the pack itself being marked)."""
    row = conn.execute(
        """
        SELECT
            EXISTS(SELECT 1 FROM user_marks WHERE pack_id = ? AND user_id = ? AND kind = 'favorite') AS favorited,
            EXISTS(SELECT 1 FROM user_marks WHERE pack_id = ? AND user_id = ? AND kind = 'wishlist') AS wishlisted
        """,
        (pack_id, user_id, pack_id, user_id),
    ).fetchone()
    return bool(row["favorited"]), bool(row["wishlisted"])


@dataclass(frozen=True)
class PackWishes:
    """Who wished a pack, for the line its card carries while the list
    is filtered to the wishlist: the people who wished the pack itself,
    and each of its models someone wished, with who."""

    #: The display names that wished the pack itself, in name order.
    pack_by: tuple[str, ...] = ()
    #: (relative path, display name) for each wish on one of its models,
    #: in path order.
    models: tuple[tuple[str, str], ...] = ()


def wishes_for_packs(conn: sqlite3.Connection, pack_ids: Sequence[int]) -> dict[int, PackWishes]:
    """Every wish on these packs and on their models, whoever made it:
    the wishlist is shared across accounts (architecture.md, "Print
    technology, printed status, marks"), so the household reads who
    wants what.

    Only packs some wish touches are in the answer. The caller hands
    over packs the reader may see, and a model is seen with its pack, so
    nothing here asks about visibility again.

    The model wishes are found FROM the marks, as the `wish:` filter
    finds them: from the page's packs to their models would walk 209,943
    rows for the 24 largest packs at the target library. CROSS JOIN
    keeps the marks the outer loop.
    """
    if not pack_ids:
        return {}
    placeholders = ",".join("?" * len(pack_ids))
    pack_by: dict[int, list[str]] = {}
    for pack_id, name in conn.execute(
        f"""
        SELECT um.pack_id, u.display_name
        FROM user_marks um JOIN users u ON u.id = um.user_id
        WHERE um.kind = 'wishlist' AND um.pack_id IN ({placeholders})
        ORDER BY u.display_name COLLATE NOCASE, u.id
        """,
        list(pack_ids),
    ):
        pack_by.setdefault(pack_id, []).append(name)
    models: dict[int, list[tuple[str, str]]] = {}
    for pack_id, path, name in conn.execute(
        f"""
        SELECT m.pack_id, m.relative_path, u.display_name
        FROM user_marks um
        CROSS JOIN models m ON m.id = um.model_id
        JOIN users u ON u.id = um.user_id
        WHERE um.kind = 'wishlist' AND um.model_id IS NOT NULL AND m.pack_id IN ({placeholders})
        ORDER BY m.relative_path, u.display_name COLLATE NOCASE, u.id
        """,
        list(pack_ids),
    ):
        models.setdefault(pack_id, []).append((path, name))
    return {
        pack_id: PackWishes(tuple(pack_by.get(pack_id, ())), tuple(models.get(pack_id, ())))
        for pack_id in pack_by.keys() | models.keys()
    }


# The letter a pack files under in the A-Z strip. upper() and the
# comparison are both ASCII-only in SQLite, which is the behaviour this
# wants rather than a limitation to work around: a name starting with a
# Cyrillic "С" sorts above "Z" byte-wise and so lands in "#", where it
# belongs - it is not a C, however identical it looks. Measured on a
# library of 1.2 million files: 390 of 11,768 names start with no letter
# at all, and five more with a letter that is not ASCII.
_INITIAL_SQL = "upper(substr(trim(p.display_name), 1, 1))"

_ASCII_UPPERCASE = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ")

#: The bucket every non-A-Z initial falls into. One character, so it can
#: sit in the strip as a label without special-casing the template.
OTHER_INITIALS = "#"


@dataclass(frozen=True)
class Term:
    """One search term, and whether it was negated.

    Lives here rather than in webui/search_query.py because both sides
    need it and the dependency only runs one way: search_query.py
    already imports from this package, and this package deliberately
    knows nothing about the WebUI.

    A bare `str` means the same as `Term(str)` everywhere a term is
    accepted, which is what keeps every caller that predates negation -
    the CLI, and a good many tests - working unchanged.
    """

    text: str
    negated: bool = False


def _as_term(value: "str | Term") -> tuple[str, bool]:
    return (value, False) if isinstance(value, str) else (value.text, value.negated)

#: Sort key -> the ORDER BY terms it expands to, each with the direction
#: it reads best in by default (newest first, but names A-Z). A key may
#: be prefixed with "-" by the caller to reverse it.
#:
#: A term may carry a third element, a NULLS clause that reversing does
#: NOT flip. Size is the one that needs it: a pack the content index has
#: not finished has no size (pack_size_sql), and "smallest first" opening
#: on a screen of unknowns during an import is not an order anyone chose.
#:
#: **Every one of these is completed with `p.id` before it is used.** Not
#: cosmetic: LIMIT/OFFSET over a non-unique sort key lets SQLite return
#: tied rows in a different arbitrary order per query, so a pack can
#: appear on two consecutive pages while another is never shown at all.
#: Sorting by category makes that near-certain rather than theoretical -
#: one tie group of 3,157 rows on a library of 1.2 million files - and
#: endless scrolling is what makes it visible, because the duplicate
#: lands in the same viewport as the original.
_SORTS: dict[str, tuple[tuple[str, ...], ...]] = {
    "name": (("p.display_name COLLATE NOCASE", "ASC"),),
    "added": (("p.accepted_at", "DESC"),),
    "category": (("p.category COLLATE NOCASE", "ASC"), ("p.display_name COLLATE NOCASE", "ASC")),
    "models": (("(SELECT COUNT(*) FROM models ms WHERE ms.pack_id = p.id)", "DESC"),),
    "size": ((pack_size_sql("p"), "DESC", "NULLS LAST"),),
}
DEFAULT_SORT = "added"


def normalize_sort(sort: str | None) -> str:
    """A sort key reduced to its canonical form: a key of _SORTS,
    optionally "-" prefixed, with anything else folded to DEFAULT_SORT.

    An unknown key falls back to the default rather than raising: this
    is reached straight from a query string, and a stale bookmark should
    show the library rather than a 500. It is a function of its own, and
    not just the first lines of sort_terms, because the WebUI remembers
    the chosen sort for the rest of the session (see
    webui/session_prefs.py) - what gets remembered has to be the same
    thing the ORDER BY was built from, or the chips light up for an
    order the list is not in.
    """
    key = (sort or DEFAULT_SORT).strip()
    descending = key.startswith("-")
    key = key.lstrip("-")
    if key not in _SORTS:
        return DEFAULT_SORT
    return f"-{key}" if descending else key


def sort_terms(sort: str | None) -> str:
    """The ORDER BY body for a sort key, always ending in p.id."""
    key = normalize_sort(sort)
    descending = key.startswith("-")
    key = key.lstrip("-")
    flip = {"ASC": "DESC", "DESC": "ASC"}
    terms = [
        " ".join([expression, flip[direction] if descending else direction, *nulls])
        for expression, direction, *nulls in _SORTS[key]
    ]
    terms.append(f"p.id {'DESC' if descending else 'ASC'}")
    return ", ".join(terms)


def _like_literal_fragments(pattern: str) -> list[str]:
    r"""The runs of literal text in a SQL LIKE pattern, with the wildcards
    taken out and the `\` escapes undone.

    The inverse of webui/search_query.py's glob_to_like, and it has to
    agree with it about what an escape is: that function escapes `\`,
    `%` and `_` before turning the user's `*` and `?` into `%` and `_`,
    so an escaped `\%` here is a literal percent the user typed and an
    unescaped `%` is a wildcard. Reading them the same way round is what
    keeps `50%` searchable.
    """
    fragments: list[str] = []
    current: list[str] = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "\\" and index + 1 < len(pattern):
            current.append(pattern[index + 1])
            index += 2
        elif char in "%_":
            if current:
                fragments.append("".join(current))
                current = []
            index += 1
        else:
            current.append(char)
            index += 1
    if current:
        fragments.append("".join(current))
    return fragments


def fts_match_for_like(pattern: str) -> str | None:
    """An FTS5 MATCH expression that is guaranteed to match a SUPERSET of
    what `pattern` matches, or None when the index cannot help.

    Superset is the entire contract, and it is what makes this safe to
    put in front of a filter that still has to be right. Every query
    keeps its original `LIKE` on the rows this narrows to, so:

    * matching too much costs a few microseconds of filtering;
    * matching too little silently loses search results.

    So the expression only ever ANDs the literal fragments, never tries
    to express the wildcards between them, and drops any fragment too
    short to be a trigram. `%warden%jameson%` becomes `"warden" AND
    "jameson"` - every path the LIKE would accept contains both, and the
    LIKE is what then insists they appear in that order. A term with no
    fragment of three characters (`ab`, `a*b`) returns None, and its
    caller keeps the unindexed scan.

    Case folding runs the same way. LIKE folds ASCII only; the trigram
    tokenizer folds at least that much, so MATCH stays the wider of the
    two - the safe direction.

    A fragment carrying a NUL gives up the index instead of building an
    expression out of it: SQLite's C API stops at the NUL and leaves the
    quoting open, which is "unterminated string" rather than an empty
    result. The search box strips NULs before a term ever gets here
    (webui/search_query.py); this is the second line, for a caller that
    is not that box. Falling back to the plain LIKE is always allowed -
    the contract is a SUPERSET or None.
    """
    fragments = _like_literal_fragments(pattern)
    if any("\x00" in fragment for fragment in fragments):
        return None
    usable = [f for f in fragments if len(f) >= _FTS_MIN_FRAGMENT]
    if not usable:
        return None
    return " AND ".join('"' + fragment.replace('"', '""') + '"' for fragment in usable)


#: The most model rows the indexed path will agree to look at before
#: handing the term back to the plain scan. A budget in rows rather than
#: a fraction of the library, because that is what it really is: ~100,000
#: rowid lookups into `models` is ~20 ms, and that number does not change
#: when the library grows.
_FTS_MAX_CANDIDATES = 100_000


def _trigram_probes(pattern: str) -> list[str]:
    """The trigrams a term is judged by, or [] when the index cannot help
    with it at all.

    Up to three, from the LONGEST literal fragment: its first, middle and
    last three characters. Longest because it is the most distinctive
    part of what was typed. Any one of them is an upper bound on the
    whole phrase - a phrase never matches more documents than one of its
    trigrams does - so the rarest of the three is the tightest bound
    this can afford to ask for.

    Three rather than one. One, the first, judged `superhen` by `sup` -
    230,921 paths, over the budget - and sent a 931-model term to the
    scan, at 289 ms; `erh` or `hen` says what it is. Not the whole
    phrase: that costs 26-32 ms to ask about for a common one, most of
    what the query itself costs.
    """
    usable = [f for f in _like_literal_fragments(pattern) if len(f) >= _FTS_MIN_FRAGMENT]
    if not usable:
        return []
    fragment = max(usable, key=len)
    last = len(fragment) - _FTS_MIN_FRAGMENT
    probes = [fragment[offset : offset + _FTS_MIN_FRAGMENT] for offset in (0, last // 2, last)]
    return list(dict.fromkeys(probes))


def _index_is_selective_enough(conn: sqlite3.Connection, pattern: str) -> bool:
    """Whether the trigram index should be used for this term, or whether
    it would be slower than the scan it replaces.

    **This exists because the index is not always a win, and the losing
    case is one somebody types.** The plain `EXISTS ... LIKE` stops at a
    pack's first matching model, so it gets FASTER the commoner the term
    is; the index gets slower, because it enumerates every match. On the
    reference library `stl` appears in 87% of paths, and end to end -
    list, facet counts and total, three passes over the same filter -
    that is 40 ms scanned against 417 ms indexed. Past the search box's
    300 ms debounce, which is the exact failure this item exists to
    prevent, reintroduced from the other side.

    Measured crossover: around 80,000 matching models. Below it the index
    wins by 4-30x, above it the scan wins.

    **At most three probes, each bounded, each on one trigram**
    (_trigram_probes), which is what keeps the question cheaper than
    either answer: LIMIT caps each at _FTS_MAX_CANDIDATES rows however
    common the trigram is (3.6 ms at the worst measured), the first one
    under budget ends it, and one trigram at a time rather than the whole
    phrase because probe cost scales with the trigram count - the 8
    trigrams of `_supported` cost 32 ms to ask about. The worst case, all
    three common, adds ~7 ms to a query that is then a scan costing over
    100 - once per render, since the answer is remembered for a few
    seconds (_SELECTIVITY_MEMORY_SECONDS).

    Over-estimating is the safe direction and the only one this can get
    wrong: a rare phrase all three of whose sampled trigrams happen to be
    common is handed to the scan, which costs what that search costs
    today and no more. Under-estimating is impossible, because each bound
    is a real property of the phrase.
    """
    main = next((row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"), "")
    key = (main, pattern, _FTS_MAX_CANDIDATES)
    now = time.monotonic()
    seen = _selectivity_seen.get(key)
    if seen is not None and now - seen[0] < _SELECTIVITY_MEMORY_SECONDS:
        return seen[1]
    answer = False
    for probe in _trigram_probes(pattern):
        escaped = probe.replace('"', '""')
        hits = conn.execute(
            "SELECT COUNT(*) FROM (SELECT 1 FROM models_fts WHERE models_fts MATCH ? LIMIT ?)",
            (f'"{escaped}"', _FTS_MAX_CANDIDATES + 1),
        ).fetchone()[0]
        if hits <= _FTS_MAX_CANDIDATES:
            answer = True
            break
    if len(_selectivity_seen) >= 512:
        _selectivity_seen.clear()
    _selectivity_seen[key] = (now, answer)
    return answer


#: How long a selectivity decision is reused for the same term against
#: the same database. One render asks twice - the list, then the facet
#: counts above it - and every chunk the page loads as it scrolls asks
#: again; with up to three probes each, that doubles what the probes
#: cost. Seconds, not longer: a decision only picks which of two paths
#: computes the SAME rows, so a stale one costs time and never changes a
#: result, but the library does change.
_SELECTIVITY_MEMORY_SECONDS = 5.0
_selectivity_seen: dict[tuple[str, str, int], tuple[float, bool]] = {}


#: The fields a bare term unions. Each key in the query language is the
#: same match narrowed to one of them (architecture.md, "Search"). The files
#: are all files of a pack, its models among them, so `model:` is no field
#: of its own here.
_ALL_TEXT_FIELDS = ("name", "category", "tag", "file")


def _tag_arm_sql(user_id: int | None) -> str:
    """Packs carrying a tag whose name matches, EXCLUDING the tags this
    reader has hidden.

    **Uncorrelated on purpose.** `tag_id IN (SELECT id FROM tags WHERE
    name LIKE ?)` scans the vocabulary - a few hundred rows - ONCE, and
    the outer `IN` then seeks `pack_tags` by an indexed column. Written
    as a correlated `EXISTS` over the join it would re-run per pack,
    which cost 36 s a page at a library of a million files.

    The hidden check is correlated, and that is fine: it is a primary-key
    lookup on `pack_tag_hidden(user_id, pack_id, tag_id)`. It has to be
    here rather than only in the chips, or typing a word would find a
    pack by a tag its reader has hidden - the view and the search have to
    agree (architecture.md, "Print technology, printed status, marks").
    """
    hidden = (
        " AND NOT EXISTS (SELECT 1 FROM pack_tag_hidden h "
        "WHERE h.user_id = ? AND h.pack_id = pt.pack_id AND h.tag_id = pt.tag_id)"
        if user_id is not None
        else ""
    )
    return (
        "p.id IN (SELECT pt.pack_id FROM pack_tags pt WHERE pt.tag_id IN "
        "(SELECT id FROM tags WHERE name LIKE ? ESCAPE '\\')" + hidden + ")"
    )


def _model_arm_sql(conn: sqlite3.Connection | None, term: str) -> tuple[str, list]:
    """The model-file-name arm, which is `model:`.

    `models_fts` narrows to the paths containing every literal fragment
    of the term and the SAME `LIKE` then filters what comes back, so the
    wildcards, the ordering between fragments and the escaping all keep
    working unchanged. See fts_match_for_like for why that is the only
    arrangement that is safe.

    **A term with no three-character fragment cannot ask the index**
    (`ab`, `v2`, `a*b`), and gets the full scan: `model:v2` matching
    nothing would be a lie rather than a saving. The twelve-term cap
    bounds what that can cost.

    No connection means nobody can be asked how selective the term is -
    which is only ever a test composing SQL directly. The index is the
    right default there.
    """
    match = fts_match_for_like(term)
    if match is None or (conn is not None and not _index_is_selective_enough(conn, term)):
        return (
            "EXISTS (SELECT 1 FROM models m WHERE m.pack_id = p.id "
            "AND m.relative_path LIKE ? ESCAPE '\\')",
            [term],
        )
    return (
        "p.id IN (SELECT m.pack_id FROM models_fts f JOIN models m ON m.id = f.rowid "
        "WHERE f.models_fts MATCH ? AND m.relative_path LIKE ? ESCAPE '\\')",
        [match, term],
    )


def _file_arm_sql(fits: str, params: list) -> tuple[str, list]:
    """A pack holding a file that `fits`, a condition on `f.relative_path`.

    Every file of the pack, as the content index lists them. A pack whose
    files have not been read yet is asked by its models, which are known from
    the day the pack was accepted.

    **No text index, unlike the models'.** The lookup reads the covering
    index of (pack_id, relative_path) and stops at a pack's first file that
    fits: 75 to 120 ms over the 948,000 files of a library of 11,000 packs for
    a rare word, 18 ms for one that most packs hold. packs_with_text runs it
    once a page.
    """
    return (
        f"(EXISTS (SELECT 1 FROM pack_files f WHERE f.pack_id = p.id AND {fits}) "
        f"OR (p.files_indexed_at IS NULL AND EXISTS (SELECT 1 FROM models f WHERE f.pack_id = p.id AND {fits})))",
        [*params, *params],
    )


#: The end of a path after its last dot: SQLite has no function for it
#: (file_kinds.SLICED_FILES). For a name without a dot it runs back into the
#: folder, so it then holds a slash.
_AFTER_LAST_DOT_SQL = "substr(f.relative_path, length(rtrim(f.relative_path, replace(f.relative_path, '.', ''))) + 1)"


def _extension_arm_sql(extension: str) -> tuple[str, list]:
    """`ext:`, a pack holding a file with this extension: a LIKE pattern too,
    but of the extension alone, with nothing put around it. `gcode.3mf` is one.

    A wildcard would run over dots and slashes, and `st*` find `a.stand/b.txt`.
    So the part after the last dot is asked as well, in the few files that the
    first comparison leaves: asked of every file it takes eight times as long.
    """
    fits = "f.relative_path LIKE ? ESCAPE '\\'"
    params = [f"%.{extension}"]
    if "%" in extension or "_" in extension:
        fits += f" AND {_AFTER_LAST_DOT_SQL} LIKE ? ESCAPE '\\' AND instr({_AFTER_LAST_DOT_SQL}, '/') = 0"
        params.append(extension.rpartition(".")[2])
    return _file_arm_sql(fits, params)


def _text_term_sql(
    conn: sqlite3.Connection | None,
    term: str,
    *,
    fields: Sequence[str],
    user_id: int | None,
    negated: bool = False,
) -> tuple[str, list]:
    """One search term, ORed across the fields it is allowed to match.

    The pack's own name is a plain scan, and deliberately: `packs`
    is 11,768 rows against `models`' 729,062, so it costs under a
    millisecond and indexing it would mean a second FTS table over a
    second content table for no measurable gain. The category is the
    same scan over the same rows, so it is very nearly free to add. The
    files come last, and are read only for a pack that nothing before them
    found.

    **A negated term is NOT over the whole disjunction**, never over one
    arm: `!dragon` is "no field of this pack says dragon", and negating
    the arms one at a time would quietly answer "some field does not",
    which every pack satisfies. The same shape, and the same reason, as
    the favorite and wishlist negations in _filter_clauses.

    COALESCE is load-bearing rather than defensive. `p.category` is
    nullable - the backfill leaves it NULL for a row it cannot derive one
    for - and `NULL LIKE '%x%'` is NULL, so `NOT (0 OR NULL)` is NULL and
    a pack with no category at all would fall out of `!dragon`, which is
    exactly the set it belongs in.

    **A term and its negation partition the library**, and that is the
    invariant to preserve if any of this is ever changed:
    `count(X) + count(!X) == count(*)` for every X and every key. It is
    what stops a pack being invisible to both halves of a question.
    """
    arms: list[str] = []
    params: list = []
    for field in fields:
        if field == "name":
            arms.append("p.display_name LIKE ? ESCAPE '\\'")
            params.append(term)
        elif field == "category":
            arms.append("p.category LIKE ? ESCAPE '\\'")
            params.append(term)
        elif field == "tag":
            arms.append(_tag_arm_sql(user_id))
            params.append(term)
            if user_id is not None:
                params.append(user_id)
        elif field == "model":
            sql, arm_params = _model_arm_sql(conn, term)
            arms.append(sql)
            params.extend(arm_params)
        elif field == "file":
            sql, arm_params = _file_arm_sql("f.relative_path LIKE ? ESCAPE '\\'", [term])
            arms.append(sql)
            params.extend(arm_params)
        elif field == "extension":
            sql, arm_params = _extension_arm_sql(term)
            arms.append(sql)
            params.extend(arm_params)
    joined = f"({' OR '.join(arms)})" if len(arms) > 1 else arms[0]
    return (f"NOT COALESCE({joined}, 0)" if negated else joined, params)


#: "This pack's card shows a picture" over an aliased `packs` row `p`:
#: a rendered cover, or a model with a thumbnail - the rule
#: images.pack_list_stats draws the card by (has_cover, thumb_model_id),
#: and test_pack_filters.py holds the two to the same answer. Through
#: idx_thumbnails_present, as thumbnail_counts_by_pack is, so a probe
#: never lands on a leaf full of image bytes.
PREVIEW_SQL = (
    "(EXISTS (SELECT 1 FROM pack_covers pc WHERE pc.pack_id = p.id AND pc.generated_at IS NOT NULL) "
    "OR EXISTS (SELECT 1 FROM models m JOIN images.thumbnails t INDEXED BY idx_thumbnails_present "
    "ON t.model_id = m.id WHERE m.pack_id = p.id))"
)


#: What `type:` says for a pack with no print technology.
NO_TECHNOLOGY = "none"

#: The marks each `type:` finds: what is marked both can be printed either
#: way, so resin and FDM find it too.
_TECHNOLOGY_MARKS = {"resin": ("resin", "both"), "fdm": ("fdm", "both")}

#: Whether a pack has a print technology: its own, or one set on a model
#: of it, as `type:resin` finds either. The partial index of models with
#: one answers the second half. The statistics page counts by it too.
HAS_TECHNOLOGY_SQL = (
    "(p.print_technology IS NOT NULL "
    "OR p.id IN (SELECT pack_id FROM models WHERE print_technology IS NOT NULL))"
)


def _filter_clauses(
    conn: sqlite3.Connection | None = None,
    *,
    any_terms: list[str | Term] | None = None,
    name_terms: list[str | Term] | None = None,
    tag_terms: list[str | Term] | None = None,
    model_terms: list[str | Term] | None = None,
    file_terms: list[str | Term] | None = None,
    ext_terms: list[str | Term] | None = None,
    found: Collection[int] | None = None,
    technologies: list[str | Term] | None = None,
    statuses: list[str | Term] | None = None,
    favorite: bool | None = None,
    wishlist: bool | None = None,
    preview: bool | None = None,
    has_models: bool | None = None,
    corrupted: bool | None = None,
    tagged: bool | None = None,
    user_id: int | None = None,
    categories: list[str | Term] | None = None,
    libraries: list[str | Term] | None = None,
    starts: list[str | Term] | None = None,
    include_hidden: bool = True,
    skip: Collection[str] = (),
) -> tuple[str, list]:
    """The WHERE body shared by search_packs and pack_facet_counts, so
    the list and the counts above it can never disagree about what is
    being filtered.

    `skip` names filters to leave out, which is what makes the facets
    usable: the A-Z strip's counts must ignore the letter already
    selected, or every other letter reads 0 and the strip becomes a
    dead end once it is used.
    """
    clauses: list[str] = []
    params: list = []

    # First, and never skippable: a facet may ignore its own filter, but
    # nothing may ignore this one. It is what keeps a hidden pack out of
    # the list, out of the category dropdown and out of the A-Z counts -
    # a strip that says "3" for a letter showing nothing has told the
    # reader a hidden pack exists.
    if not include_hidden:
        clauses.append(visible_to_viewers_sql())
    # Nor this one: a pack that is on its way to another library is in no
    # list until it is there.
    if not_in_line := not_in_line_sql(conn):
        clauses.append(not_in_line)

    # What packs_with_text found, in place of the terms themselves.
    if found is not None:
        clauses.append("p.id IN (SELECT value FROM json_each(?))")
        params.append(json.dumps(list(found)))

    for value in any_terms or []:
        term, negated = _as_term(value)
        # A bare term searches EVERYTHING: the pack's name, its
        # category, its tags and the names of its files. "A loose string
        # search will be comprehensive, yet still allowing disciplined
        # searching" - the keys below are the same match narrowed to one
        # of these fields, so they partition what this unions.
        sql, term_params = _text_term_sql(
            conn, term, fields=_ALL_TEXT_FIELDS, user_id=user_id, negated=negated
        )
        clauses.append(sql)
        params.extend(term_params)

    for value in name_terms or []:
        term, negated = _as_term(value)
        # `name:` - the pack's own title, and only that. It used to be a
        # synonym for a bare term and searched model paths with it;
        # narrowing it is what makes the four keys a partition.
        sql, term_params = _text_term_sql(
            conn, term, fields=("name",), user_id=user_id, negated=negated
        )
        clauses.append(sql)
        params.extend(term_params)

    for value in tag_terms or []:
        term, negated = _as_term(value)
        sql, term_params = _text_term_sql(
            conn, term, fields=("tag",), user_id=user_id, negated=negated
        )
        clauses.append(sql)
        params.extend(term_params)

    for value in model_terms or []:
        term, negated = _as_term(value)
        sql, term_params = _text_term_sql(
            conn, term, fields=("model",), user_id=user_id, negated=negated
        )
        clauses.append(sql)
        params.extend(term_params)

    for field, values in (("file", file_terms), ("extension", ext_terms)):
        for value in values or []:
            term, negated = _as_term(value)
            sql, term_params = _text_term_sql(conn, term, fields=(field,), user_id=user_id, negated=negated)
            clauses.append(sql)
            params.extend(term_params)

    # `IN (SELECT pack_id ...)` rather than a correlated EXISTS for both
    # of these, so the partial covering indexes added in schema 20 can
    # answer them outright: the subquery reads only the handful of rows
    # that declare a technology or a printed status, and never touches
    # the models table. As a correlated EXISTS it was a full scan per
    # pack-list query - 60 ms and 164 ms on the reference library.
    for term in technologies or ():
        technology, negated = _as_term(term)
        if technology == NO_TECHNOLOGY:
            declared, asked = f"NOT {HAS_TECHNOLOGY_SQL}", []
        else:
            marks = _TECHNOLOGY_MARKS.get(technology, (technology,))
            holes = ", ".join("?" * len(marks))
            declared = (
                f"(p.print_technology IN ({holes}) OR p.id IN ("
                f"SELECT pack_id FROM models WHERE print_technology IN ({holes})))"
            )
            asked = [*marks, *marks]
        # COALESCE: both `print_technology` columns are nullable, so
        # `type:!resin` on a pack nobody has classified is `NOT (NULL OR
        # 0)` = NULL, and it would drop out. It belongs in:
        # `type:!resin` leaves out the packs known to be resin. A pack
        # with a resin MODEL still leaves, NULL pack column or not,
        # because `NULL OR 1` is 1.
        clauses.append(f"NOT COALESCE({declared}, 0)" if negated else declared)
        params.extend(asked)

    for term in statuses or ():
        status, status_negated = _as_term(term)
        # The redundant-looking second conjunct is what gets the partial
        # index used at all. SQLite will only pick a partial index when
        # it can prove the query implies the index's own WHERE clause,
        # and its prover does not get from `= 'successful'` to
        # `<> 'none'` - measured, it plans a full SCAN of models without
        # this and a COVERING INDEX search with it (164 ms against
        # ~1 ms). Repeating the clause verbatim is the documented way to
        # hand it the proof.
        #
        # And `status:none` must NOT get it, which is why this is a
        # branch and not a constant tail: that value is the complement of
        # what the index covers, so adding the conjunct would turn a
        # legal search into one that always answers nothing.
        #
        # It gets a correlated EXISTS instead, which is the one place in
        # this function where correlating is the cheap shape. The comment
        # here used to call the scan "the honest cost" of asking which
        # packs have an unprinted model; it is not, because the answer is
        # yes for nearly every pack and a correlated probe stops at that
        # pack's first `none` row. Measured on the reference library
        # (11,768 packs, 729,062 models): 74.0 ms for the uncorrelated
        # `IN` and its full SCAN of models, 9.1 ms for this, the same
        # 10,685 packs out.
        #
        # Negated, `status:!none` is "nothing in this pack is still
        # unprinted" - everything in it has been printed, one way or the
        # other - and `status:!successful` is "nothing in it printed
        # successfully". Both are NOT over the same expression rather
        # than a different one: `printed_status` is NOT NULL DEFAULT
        # 'none' and `models.pack_id` is NOT NULL, so neither shape can
        # produce a NULL here, and the COALESCE is for the reader and
        # for whatever the columns become.
        if status == "none":
            positive = "EXISTS (SELECT 1 FROM models m WHERE m.pack_id = p.id AND m.printed_status = ?)"
        else:
            positive = (
                "p.id IN (SELECT pack_id FROM models "
                "WHERE printed_status = ? AND printed_status <> 'none')"
            )
        clauses.append(f"NOT COALESCE({positive}, 0)" if status_negated else positive)
        params.append(status)

    # Both marks are matched at pack level OR model level, so the
    # negation has to be NOT over the WHOLE disjunction - "neither this
    # pack nor any of its models is marked". Negating only one arm is the
    # silent-narrowing bug this shape avoids by construction.
    #
    # The model-level arm is driven FROM the marks: `p.id IN (the packs of
    # the marked models)` is one uncorrelated subquery, evaluated once,
    # costing about as many lookups as there are marks. The shape it
    # replaced - EXISTS over this pack's models joined to their marks -
    # probed every model of every pack, 729,062 of them at the target
    # library, and for the shared wishlist each probe scanned the marks as
    # well: 36 s a page at 10,000 marks.
    if favorite is not None:
        if user_id is None:
            raise ValueError("search_packs: favorite filtering needs user_id - a favorite is per-user")
        marked = (
            "(EXISTS (SELECT 1 FROM user_marks um WHERE um.pack_id = p.id "
            "AND um.kind = 'favorite' AND um.user_id = ?) "
            "OR p.id IN (SELECT m.pack_id FROM user_marks um JOIN models m ON m.id = um.model_id "
            "WHERE um.kind = 'favorite' AND um.user_id = ?))"
        )
        clauses.append(marked if favorite else f"NOT {marked}")
        params.extend([user_id, user_id])

    if wishlist is not None:
        # No user_id: the wishlist is shared on purpose (see the docstring).
        marked = (
            "(EXISTS (SELECT 1 FROM user_marks um WHERE um.pack_id = p.id AND um.kind = 'wishlist') "
            "OR p.id IN (SELECT m.pack_id FROM user_marks um JOIN models m ON m.id = um.model_id "
            "WHERE um.kind = 'wishlist'))"
        )
        clauses.append(marked if wishlist else f"NOT {marked}")

    # `preview:` is what the card shows (some packs can never get a
    # preview): a picture when the pack has a rendered cover, or else a
    # model with a thumbnail - pack_list_stats's rule, which PREVIEW_SQL
    # restates. Correlated, and the cover probe first: a pack with either
    # stops at once, and only one with neither reads all its models. While
    # a library's thumbnails wait that is most of its packs (83 ms over
    # 12,180 packs); once they are rendered it is the few that can never
    # have one.
    if preview is not None:
        clauses.append(PREVIEW_SQL if preview else f"NOT {PREVIEW_SQL}")

    # `hasmodels:` - whether the pack holds a model file at all: a
    # folder of images alone, to delete or to merge into the pack it is
    # the cover of. One covering-index probe a pack.
    if has_models is not None:
        holds = "EXISTS (SELECT 1 FROM models m WHERE m.pack_id = p.id)"
        clauses.append(holds if has_models else f"NOT {holds}")

    # `corrupted:` - whether one of the pack's models' files was found
    # damaged, cut short, empty or holding no model. The corrupted rows
    # once, towards their packs: models.pack_id is NOT NULL, so NOT IN is
    # safe.
    if corrupted is not None:
        clauses.append(f"p.id {'IN' if corrupted else 'NOT IN'} ({CORRUPTED_PACKS_SQL})")

    # `tagged:` - whether the pack carries a tag. A tag this reader has
    # hidden is none to them, as `tag:` has it. One index probe a pack,
    # which stops at its first tag.
    if tagged is not None:
        shown = ""
        if user_id is not None:
            shown = (
                " AND NOT EXISTS (SELECT 1 FROM pack_tag_hidden h "
                "WHERE h.user_id = ? AND h.pack_id = pt.pack_id AND h.tag_id = pt.tag_id)"
            )
            params.append(user_id)
        carries = f"EXISTS (SELECT 1 FROM pack_tags pt WHERE pt.pack_id = p.id{shown})"
        clauses.append(carries if tagged else f"NOT {carries}")

    # `in:` is the CATEGORY alone. It used to match a tag as well, which
    # made sense only while tags were called secondary categories; `tag:`
    # is theirs now.
    #
    # And it is an EXACT name, unlike every other key here, because this
    # is the key the filter row's dropdown writes: that control shows a
    # count per category, and a substring `in:` would return packs from
    # "Board Games" under a dropdown entry reading "Games (263)". Two
    # filter systems that can disagree is the thing the filter row exists
    # to avoid. A partial category name is what a bare term is for.
    if "categories" not in skip:
        for value in categories or []:
            category, negated = _as_term(value)
            if negated:
                # IS NULL first, and not for tidiness: `p.category` is
                # nullable, and `NULL <> 'Star Wars'` is NULL, so a pack
                # filed nowhere would drop out of `in:!"Star Wars"` -
                # the one set it certainly belongs in.
                clauses.append("(p.category IS NULL OR p.category <> ? COLLATE NOCASE)")
            else:
                clauses.append("p.category = ? COLLATE NOCASE")
            params.append(category)

    # `library:` names a library by its label, exactly and in any case, as
    # `in:` names a category - the filter row's Library dropdown writes
    # it. Labels are unique in any case (library_folders._label), so a
    # name is one library or none.
    if "libraries" not in skip:
        for value in libraries or []:
            label, negated = _as_term(value)
            named = "SELECT id FROM library_folders WHERE label = ? COLLATE NOCASE"
            # IS NULL first, as for a category: `folder_id` is nullable,
            # and `NULL NOT IN (...)` is NULL.
            clauses.append(
                f"(p.folder_id IS NULL OR p.folder_id NOT IN ({named}))" if negated else f"p.folder_id IN ({named})"
            )
            params.append(label)

    for term in starts or () if "starts" not in skip else ():
        initial, starts_negated = _as_term(term)
        # Normalised to a bucket by the same rule pack_facet_counts folds
        # its counts with, so the filter and the strip agree by
        # construction: A-Z is itself, everything else is "#". Without
        # that, starts:3 would match a pack the strip files under "#"
        # and offers under no other label - reachable, but by a name
        # nothing displays.
        bucket = initial.upper() if initial.upper() in _ASCII_UPPERCASE else OTHER_INITIALS
        if bucket == OTHER_INITIALS:
            positive = f"{_INITIAL_SQL} NOT BETWEEN 'A' AND 'Z'"
        else:
            positive = f"{_INITIAL_SQL} = ?"
            params.append(bucket)
        clauses.append(f"NOT COALESCE({positive}, 0)" if starts_negated else positive)

    return (" AND ".join(clauses) if clauses else "1=1"), params


def _facet_query(filters: dict, conn: sqlite3.Connection | None = None) -> tuple[str, list]:
    """The single query behind pack_facet_counts, split out so a test can
    put EXPLAIN QUERY PLAN in front of it - see that function's docstring
    for why MATERIALIZED is load-bearing, and
    test_the_facet_query_evaluates_the_expensive_filter_once for the
    guard, which no behavioural test could provide (dropping the keyword
    changes the timing and nothing else).
    """
    # The shared half: everything except the three filters the facets
    # take turns ignoring. Each arm then re-applies the OTHER two, which is
    # what lets the strip keep showing C while D is selected.
    base_sql, base_params = _filter_clauses(conn, **filters, skip=("starts", "categories", "libraries"))
    category_sql, category_params = _filter_clauses(categories=filters.get("categories"))
    starts_sql, starts_params = _filter_clauses(starts=filters.get("starts"))
    library_sql, library_params = _filter_clauses(libraries=filters.get("libraries"))
    sql = f"""
        WITH matched AS MATERIALIZED (
            SELECT p.id AS id, p.category AS category, p.display_name AS display_name,
                   p.folder_id AS folder_id
            FROM packs p WHERE {base_sql}
        )
        SELECT 'letter' AS facet, {_INITIAL_SQL} AS key, COUNT(*) AS n
            FROM matched p WHERE {category_sql} AND {library_sql} GROUP BY key
        UNION ALL
        SELECT 'category', p.category, COUNT(*)
            FROM matched p WHERE {starts_sql} AND {library_sql} GROUP BY p.category
        UNION ALL
        SELECT 'library', p.folder_id, COUNT(*)
            FROM matched p WHERE {starts_sql} AND {category_sql} GROUP BY p.folder_id
    """
    return sql, [
        *base_params,
        *category_params,
        *library_params,
        *starts_params,
        *library_params,
        *starts_params,
        *category_params,
    ]


def packs_with_text(
    conn: sqlite3.Connection, *, user_id: int | None = None, **terms: list[str | Term]
) -> list[int] | None:
    """The packs that every text term fits - the `..._terms` lists of
    search_packs - or None when there is no term.

    A page needs the answer three times: for the list, for how many packs
    there are, and for the counts of the filters. A word costs one look
    through the names of all files, and the search box asks 300 ms after the
    last key, so the page asks once, here, and hands the packs to each of the
    three as `found`.
    """
    if not any(terms.values()):
        return None
    # Hidden packs too: each of the three applies its own rule about them.
    where_sql, params = _filter_clauses(conn, user_id=user_id, **terms)
    return [row[0] for row in conn.execute(f"SELECT p.id FROM packs p WHERE {where_sql}", params)]


@dataclass(frozen=True)
class PackFacets:
    """What the filter row draws above the list: how many packs sit
    under each initial, under each main category, and in each library
    (by its id)."""

    letters: dict[str, int]
    categories: list[tuple[str, int]]
    libraries: dict[int, int]


def pack_facet_counts(
    conn: sqlite3.Connection,
    *,
    any_terms: list[str | Term] | None = None,
    name_terms: list[str | Term] | None = None,
    tag_terms: list[str | Term] | None = None,
    model_terms: list[str | Term] | None = None,
    file_terms: list[str | Term] | None = None,
    ext_terms: list[str | Term] | None = None,
    found: Collection[int] | None = None,
    technologies: list[str | Term] | None = None,
    statuses: list[str | Term] | None = None,
    favorite: bool | None = None,
    wishlist: bool | None = None,
    preview: bool | None = None,
    has_models: bool | None = None,
    corrupted: bool | None = None,
    tagged: bool | None = None,
    user_id: int | None = None,
    categories: list[str | Term] | None = None,
    libraries: list[str | Term] | None = None,
    starts: list[str | Term] | None = None,
    include_hidden: bool = True,
) -> PackFacets:
    """Counts for the A-Z strip and the category and library dropdowns,
    under the filters currently in force - each facet excluding its own.

    **One query, over a MATERIALIZED CTE, and the shape is the point.**
    The expensive filter by far is a name term, because its second arm
    LIKEs all 729,062 model paths: 80 ms on a library of 1.2 million
    files against 1.5 ms for everything else. Two independent facet
    queries pay that twice, on top of the list's own - and the search
    box fires on a 300 ms debounce, so a keystroke was costing more than
    the gap between keystrokes. The CTE evaluates the shared predicate
    once and both facets group over the result.

    Measured on a library of 1.2 million files (11,768 packs, 729,062
    models), two queries -> one:

        `michael` in the box    161 ms -> 81 ms
        no filters at all       5.7 ms -> 7.8 ms

    The second row is the honest cost: materialising 11,768 rows to
    group them twice is slower than scanning a table twice when the
    scan is cheap. Two milliseconds on the case nobody waits for, in
    exchange for eighty on the case they do.

    MATERIALIZED is not decoration. Without it SQLite is free to inline
    the CTE into each arm of the UNION, which is exactly the two
    evaluations this exists to avoid.

    The signatures here and on search_packs are deliberately identical,
    so a route can build one dict of filters and pass it to both.
    """
    filters = {
        "any_terms": any_terms,
        "name_terms": name_terms,
        "tag_terms": tag_terms,
        "model_terms": model_terms,
        "file_terms": file_terms,
        "ext_terms": ext_terms,
        "found": found,
        "technologies": technologies,
        "statuses": statuses,
        "favorite": favorite,
        "wishlist": wishlist,
        "preview": preview,
        "has_models": has_models,
        "corrupted": corrupted,
        "tagged": tagged,
        "user_id": user_id,
        "categories": categories,
        "libraries": libraries,
        "starts": starts,
        "include_hidden": include_hidden,
    }
    rows = conn.execute(*_facet_query(filters, conn)).fetchall()

    letters: dict[str, int] = {}
    categories: list[tuple[str, int]] = []
    in_libraries: dict[int, int] = {}
    for facet, key, count in rows:
        if facet == "letter":
            # Folded here rather than in SQL so the bucket rule lives in
            # one place: every initial that is not a plain A-Z letter is
            # "#", and the buckets therefore partition the library
            # exactly. _filter_clauses normalises `starts` the same way,
            # so a filter can never name a bucket the strip does not show.
            bucket = key if (key or "") in _ASCII_UPPERCASE else OTHER_INITIALS
            letters[bucket] = letters.get(bucket, 0) + count
        elif facet == "library":
            if key is not None:
                in_libraries[key] = count
        elif key:
            categories.append((key, count))
    categories.sort(key=lambda pair: pair[0].lower())
    return PackFacets(letters=letters, categories=categories, libraries=in_libraries)


def libraries_viewers_see(conn: sqlite3.Connection) -> set[int]:
    """The libraries holding at least one pack a viewer may see - the ones
    the Library dropdown offers a viewer (a library whose every category
    is hidden stays invisible to viewers). The same holds for a library
    set aside, or whose first reading waits for review: every pack of it
    is hidden, so the library is too. Each library's probe stops at its
    first visible pack."""
    return {
        row[0]
        for row in conn.execute(
            f"SELECT lf.id FROM library_folders lf WHERE EXISTS ("
            f"SELECT 1 FROM packs p WHERE p.folder_id = lf.id AND {visible_to_viewers_sql()})"
        )
    }


def search_packs(
    conn: sqlite3.Connection,
    *,
    any_terms: list[str | Term] | None = None,
    name_terms: list[str | Term] | None = None,
    tag_terms: list[str | Term] | None = None,
    model_terms: list[str | Term] | None = None,
    file_terms: list[str | Term] | None = None,
    ext_terms: list[str | Term] | None = None,
    found: Collection[int] | None = None,
    technologies: list[str | Term] | None = None,
    statuses: list[str | Term] | None = None,
    favorite: bool | None = None,
    wishlist: bool | None = None,
    preview: bool | None = None,
    has_models: bool | None = None,
    corrupted: bool | None = None,
    tagged: bool | None = None,
    user_id: int | None = None,
    categories: list[str | Term] | None = None,
    libraries: list[str | Term] | None = None,
    starts: list[str | Term] | None = None,
    include_hidden: bool = True,
    sort: str | None = None,
    limit: int = 24,
    offset: int = 0,
    include_total: bool = True,
) -> tuple[list[sqlite3.Row], int | None]:
    """The term lists are expected to hold SQL LIKE patterns already
    (see webui/search_query.py's glob_to_like) - this function only
    composes the WHERE clause, it doesn't do glob translation itself.
    Each entry is a `Term`, or a plain `str` meaning an un-negated one;
    `categories` and `libraries` hold exact names rather than patterns, and
    `ext_terms` patterns of the extension alone (extension_to_like).

    favorite and wishlist are TRI-STATE: True filters to marked, False to
    unmarked, None doesn't filter (fav:no and wish:no are False, not
    None).

    **The two are deliberately not symmetric**, and a fix that made them
    so would look correct in a single-user test. architecture.md, "Print
    technology, printed status, marks": a favorite is per-user, while
    "Wishlist is shared and visible across accounts" - so fav:no means
    "not favorited BY ME" (someone else may have) and wish:no means
    "on NOBODY's wishlist". That is why only the favorite clause carries
    user_id, and why favorite filtering demands one rather than quietly
    searching every account's favorites.

    `starts` holds initials from the A-Z strip, or OTHER_INITIALS for
    everything that does not begin with an ASCII letter. Every term of
    every list is a condition of its own, and a pack meets them all:
    `technologies` of not-resin and not-FDM is the packs with neither.
    `sort` is a key
    from _SORTS, optionally "-" prefixed to reverse it; see sort_terms
    for why the result always ends in p.id.
    """
    where_sql, params = _filter_clauses(
        conn,
        any_terms=any_terms,
        name_terms=name_terms,
        tag_terms=tag_terms,
        model_terms=model_terms,
        file_terms=file_terms,
        ext_terms=ext_terms,
        found=found,
        technologies=technologies,
        statuses=statuses,
        favorite=favorite,
        wishlist=wishlist,
        preview=preview,
        has_models=has_models,
        corrupted=corrupted,
        tagged=tagged,
        user_id=user_id,
        categories=categories,
        libraries=libraries,
        starts=starts,
        include_hidden=include_hidden,
    )

    # Skippable because endless scrolling asks for chunk after chunk of
    # the same result set and only the first render has anywhere to show
    # a total. Unfiltered the COUNT is free, but a name term drags the
    # EXISTS-over-models arm into it - 80 ms on a library of 1.2 million
    # files, per chunk, for a number nothing displays.
    total = (
        conn.execute(f"SELECT COUNT(*) FROM packs p WHERE {where_sql}", params).fetchone()[0]
        if include_total
        else None
    )
    rows = conn.execute(
        f"SELECT p.* FROM packs p WHERE {where_sql} ORDER BY {sort_terms(sort)} LIMIT ? OFFSET ?",
        [*params, limit, offset],
    ).fetchall()
    return rows, total
