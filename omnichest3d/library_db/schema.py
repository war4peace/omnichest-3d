"""The schema and its migration ladder.

`initialize_schema` is the one entry point; everything else here is a
step it runs or a guard one of those steps needs. The ladder is one
transaction and every step is keyed on the STATE rather than on the
version, so replaying it against a database at any earlier version is
safe.
"""

from __future__ import annotations

import io
import re
import secrets
import sqlite3
import time
from pathlib import Path

from PIL import Image

from omnichest3d import content_kinds
from omnichest3d.constants import MODEL_EXTS, RESIN_PROJECT_EXTS, SLICED_3MF_ENDING
from omnichest3d.macos_metadata import is_macos_metadata_path
from omnichest3d.paths import category_of_pack_path
from omnichest3d.rendering import encode

from omnichest3d.library_db.common import PACK_SIZE_FROM_INDEX_SQL, _now_iso, logger
from omnichest3d.library_db.search import _FTS_MIN_FRAGMENT
from omnichest3d.library_db.users import session_key


_SCHEMA_VERSION = 107

#: The slicers ticked as tested on the way to schema 73.
FIRST_TESTED_SLICERS = ("prusaslicer", "cura", "chitubox", "lychee", "orcaslicer", "bambustudio")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS packs (
    id INTEGER PRIMARY KEY,
    unit_id TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    kind TEXT NOT NULL,
    stl_out_path TEXT NOT NULL UNIQUE,
    source_names TEXT NOT NULL,
    -- The creator-tag list's version (rule 3 of the naming chain) when a
    -- run filed the pack, or when a renaming with that rule on last
    -- renamed it. A record only: nothing reads it yet.
    marketing_strings_db_version INTEGER,
    run_id TEXT NOT NULL,
    accepted_at TEXT NOT NULL,
    print_technology TEXT CHECK (print_technology IN ('resin', 'fdm', 'both')),
    source_hash TEXT,
    dest_manifest_hash TEXT,
    -- Schema 16. The pack's MAIN category, which is the folder it sits
    -- in - a read model of stl_out_path, derived by
    -- paths.category_of_pack_path at every insert so the two cannot
    -- disagree. A pack has one; its tags are in pack_tags. Nullable only so the backfill can leave a row it
    -- cannot derive one for, rather than inventing one.
    category TEXT,
    -- Schema 17. Set by an admin; hides the pack from every viewer
    -- account. Curation, not access control - see architecture.md,
    -- "Hidden packs and categories", where hiding is decided. Never consulted by the pipeline: a
    -- hidden pack is still reconciled, still gets thumbnails, still gets
    -- covers, because hiding is about who browses it and not about what
    -- the tool does with it.
    hidden INTEGER NOT NULL DEFAULT 0,
    -- Schema 32. When a content-index pass over this pack last
    -- finished; NULL until one has. Repeated as an _ensure_column in
    -- initialize_schema for an existing database.
    files_indexed_at TEXT,
    -- Schema 40. The library this pack's folder is in: the
    -- library_folders row whose path is the longest prefix of
    -- stl_out_path, set when the row is written and by
    -- library_folders.sync for rows written before. NULL is a pack
    -- outside every library. Repeated as an _ensure_column, with its
    -- index, in initialize_schema.
    folder_id INTEGER REFERENCES library_folders(id),
    -- Schema 46. When a reading first found the folder of this pack absent -
    -- gone from the share - and NULL while it is there. Set and cleared by
    -- the missing check of reconcile and cleared by a carry. The gone list is
    -- drawn from it so that a pack moved by hand since the last reading is
    -- never listed: the next reading carries it. Repeated as an
    -- _ensure_column with its index in initialize_schema. No comma in this
    -- comment: SQLite drops the last column of a table from the last comma
    -- before it - one in a comment too (the schema 45 test in
    -- tests/unit/test_gone_packs.py).
    missing_since TEXT,
    -- Schema 48. The name this pack's folder had before the tool first
    -- renamed it automatically - the import's Pack names step - and NULL
    -- for a pack no renaming has touched: what the pack page's Revert
    -- puts back. Repeated as an _ensure_column with its index in
    -- initialize_schema. No comma in this comment either.
    original_name TEXT,
    -- Schema 49. The name a person chose for this pack's folder - typed on
    -- the list of pack renames or given on its page by a rename or a Revert
    -- - and NULL while the naming rules decide it. The rules never rename a
    -- pack that has one and the renaming renames it to this name when it is
    -- another. Any manual pack rename is the source of truth. A name typed
    -- before the pack existed is one too: in the pre-check's Pack name box
    -- or as a pack set's name or on the merge form. Repeated as an
    -- _ensure_column with its index in initialize_schema. No comma.
    chosen_name TEXT,
    -- Schema 51. The bytes the content index holds for this pack and
    -- NULL until a pass over it has finished: its size on disk
    -- (common.pack_size_sql). Kept by every writer of pack_files -
    -- never summed where it is read - because the list sorts by it.
    -- Repeated as an _ensure_column with its index in
    -- initialize_schema. No comma in this comment.
    size_bytes INTEGER
);

-- Schema 17. A category is hidden by NAME rather than by hiding the
-- packs in it, and that is the whole point: a pack filed into a hidden
-- category later must arrive hidden too, which a bulk write over
-- today's members cannot do. A category with no row here is visible.
CREATE TABLE IF NOT EXISTS hidden_categories (
    name TEXT PRIMARY KEY COLLATE NOCASE,
    hidden_at TEXT NOT NULL
);

-- Schema 88 is the shape below. A printer stands in an `area`, which is
-- optional, and a `rack`, which is not: with no area anywhere, every
-- printer is in the same place. `status` is one column of two states. A
-- retired printer is never contacted and keeps its prints. It had a third,
-- `hidden`, which only took a disabled printer out of the lists too.
-- `printer_type` has no CHECK: which technologies there are is the code's
-- list (printers.PRINTER_TYPES), and a new one needs no rebuild.
-- AUTOINCREMENT, so a page left open on a printer that was deleted never
-- acts on the next one added (as client_computers', schema 85).
CREATE TABLE IF NOT EXISTS printers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    printer_type TEXT NOT NULL,
    brand TEXT,
    model TEXT,
    purpose TEXT,
    area TEXT,
    rack TEXT NOT NULL DEFAULT '1',
    volume_x_mm REAL,
    volume_y_mm REAL,
    volume_z_mm REAL,
    created_at TEXT NOT NULL,
    moonraker_url TEXT,
    moonraker_key TEXT,
    last_seen_at TEXT,
    monitoring_enabled INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'in_use' CHECK (status IN ('in_use', 'retired'))
);

CREATE TABLE IF NOT EXISTS models (
    id INTEGER PRIMARY KEY,
    pack_id INTEGER NOT NULL REFERENCES packs(id) ON DELETE CASCADE,
    relative_path TEXT NOT NULL,
    ext TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    print_technology TEXT CHECK (print_technology IN ('resin', 'fdm', 'both')),
    printed_status TEXT NOT NULL DEFAULT 'none' CHECK (printed_status IN ('successful', 'failed', 'none')),
    printer_id INTEGER REFERENCES printers(id) ON DELETE SET NULL,
    -- Schema 25. An admin's per-model orientation correction: the
    -- signed-permutation matrix that turns a model authored the wrong way up
    -- back upright, as nine ints row-major ("1,0,0,0,0,-1,0,1,0"). NULL is
    -- identity - no correction - which is why existing rows need no
    -- backfill. DB-only metadata: it changes every picture the library
    -- draws, never the file on disk. Repeated as an _ensure_column in
    -- initialize_schema, because CREATE TABLE IF NOT EXISTS leaves an
    -- existing table alone.
    orientation TEXT,
    -- Schema 41. 1 for a model rendered while its library was read-only: it
    -- has its thumbnail, and owes the full-size preview a writable library
    -- would have been given. The thumbnail backfill writes it once the
    -- library is writable, and clears this.
    preview_owed INTEGER NOT NULL DEFAULT 0,
    -- Schema 50. 1 for a model whose file changed on disk after this tool
    -- rendered it: the full-size preview in its `_img_` folder shows the
    -- old file, so the next render writes over it rather than keeping it.
    -- Never set for a preview the archive carried in
    -- (pack_original_images), which is the author's. Cleared once a
    -- render has written the preview.
    preview_stale INTEGER NOT NULL DEFAULT 0,
    -- Schema 72. 1 for a model whose full-size preview is named by its
    -- whole file name, `_img_/<name>.<ext>.jpg`, because another model
    -- in its folder has its stem - `TESTA2.obj` beside `TESTA2.stl` -
    -- and 0 for one whose preview is `_img_/<stem>.jpg`. Decided when
    -- the model is first drawn and kept, so a file put beside it later
    -- never moves its picture (previews_folder.previews_of).
    preview_by_name INTEGER NOT NULL DEFAULT 0,
    -- Schema 74. How long the model took to read and draw, in seconds, the
    -- last time a worker drew it: what a restore's "draw them again, about
    -- ..." is worked out from. Here rather than beside the thumbnail,
    -- because the estimate is wanted exactly when thumbnails.db is not
    -- there. NULL for a model drawn before 74, or never drawn.
    draw_seconds REAL,
    UNIQUE(pack_id, relative_path)
);

-- The tag vocabulary. Schema 30 gave `name` COLLATE NOCASE, so
-- `Star Wars` and `star wars` cannot both exist, and added the two
-- columns below; `_ensure_tag_names_are_case_insensitive` is the
-- rebuild that carries an existing table over.
--
-- `kind` still allows 'category', and nothing writes it: a pack has ONE
-- category, which is the folder it sits in, and any number of tags,
-- which are never a path (architecture.md,
-- "Categorization"). The value is a vestige of the retired
-- one-main-plus-many-secondary design, kept because dropping it buys a
-- table rebuild and nothing else.
--
-- `created_by` is who MINTED the name, and it decides who may rename it:
-- a viewer may rename a tag they created while nobody else has attached
-- it to anything, and an admin may rename any. ON DELETE SET NULL, not
-- CASCADE: deleting an account must never delete the library's
-- vocabulary.
CREATE TABLE IF NOT EXISTS tags (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('category', 'tag')),
    name TEXT NOT NULL COLLATE NOCASE,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT,
    UNIQUE(kind, name)
);

-- One row per tag on a pack, shared by everybody. Schema 30 added
-- `created_by`/`created_at`, which record who put it here and decide
-- NOTHING: a viewer's "remove" hides a tag from that viewer alone
-- whoever attached it, so authorship here is attribution and
-- arbitration rather than permission.
CREATE TABLE IF NOT EXISTS pack_tags (
    pack_id INTEGER NOT NULL REFERENCES packs(id) ON DELETE CASCADE,
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT,
    PRIMARY KEY (pack_id, tag_id)
);

-- Schema 30. One row per tag a viewer has hidden on a pack, and the
-- only thing a viewer's "remove" ever writes: the shared `pack_tags`
-- row stays exactly where it was, so nobody can settle a disagreement
-- by deleting somebody else's work (architecture.md, "Print technology,
-- printed status, marks").
--
-- It reaches the SEARCH as well as the chips - `in:`/`tag:` and a bare
-- term all exclude the reader's hidden tags - which is why two accounts
-- legitimately get different counts from one library. A view and a
-- search that disagree would be worse.
CREATE TABLE IF NOT EXISTS pack_tag_hidden (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    pack_id INTEGER NOT NULL REFERENCES packs(id) ON DELETE CASCADE,
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    hidden_at TEXT NOT NULL,
    PRIMARY KEY (user_id, pack_id, tag_id)
);

-- Schema version 12. Why a model produced no thumbnail, so that "1,480
-- models rendered nothing" becomes a classifiable list instead of 1,480
-- identical mysteries. A model has a row here or a row in thumbnails,
-- never both: recording either one clears the other.
--
-- Evidence, not a verdict, until schema 71: a failure stands for as
-- long as the file is byte for byte the one that failed (`sha256`, the
-- content index's) and the drawing is the one that failed it
-- (`drawing`, thumbnailing.DRAWING); `interruptions` counts the passes
-- the server stopped in while drawing it. See record_thumbnail_failure
-- and failure_stands_sql.
CREATE TABLE IF NOT EXISTS thumbnail_failures (
    model_id INTEGER PRIMARY KEY REFERENCES models(id) ON DELETE CASCADE,
    reason TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    attempted_at TEXT NOT NULL,
    sha256 BLOB,
    drawing INTEGER,
    interruptions INTEGER NOT NULL DEFAULT 0
);

-- Schema 58: what a model's file was found to be when the thumbnail
-- backfill read it to draw it (rendering/integrity.py) - `kind`
-- 'damaged', 'cut_short', 'empty' or 'no_model', NULL for a file found
-- sound, and `detail` the clause that says how. No row: not judged. In
-- this database, not the regenerable image store: a verdict costs a read
-- of the file to make again. model_file_changed deletes the row with the
-- thumbnail.
CREATE TABLE IF NOT EXISTS model_checks (
    model_id INTEGER PRIMARY KEY REFERENCES models(id) ON DELETE CASCADE,
    kind TEXT CHECK (kind IN ('damaged', 'cut_short', 'empty', 'no_model')),
    detail TEXT NOT NULL DEFAULT '',
    checked_at TEXT NOT NULL
);
-- Schema 59: the corrupted rows alone. Every reader asks from them
-- towards their packs - the Packs view's corrupted: filter, a card's
-- badge, the Libraries page's count on its 3-second poll - so each costs
-- the corrupted rows, never the verdict on every model.
CREATE INDEX IF NOT EXISTS idx_model_checks_corrupted ON model_checks(model_id) WHERE kind IS NOT NULL;
-- Schema 61: a model the check job passed over without judging it - its
-- file changed since the library was read, gone, too large to read here,
-- one no reader could judge, or one the share refused - and the
-- library's reading it was found under (`reading_id`, a library_imports
-- id). The job and the Libraries page's count leave it out while that
-- reading is the library's latest: the next reading settles a changed
-- file and forgets a gone one, and what the check could not read is
-- offered again after it. A reading that finds a model's file changed
-- drops its row, so that once drawn again it is offered again.
CREATE TABLE IF NOT EXISTS model_checks_passed (
    model_id INTEGER PRIMARY KEY REFERENCES models(id) ON DELETE CASCADE,
    reading_id INTEGER NOT NULL,
    reason TEXT NOT NULL CHECK (reason IN ('changed', 'gone', 'too_large', 'unreadable', 'refused')),
    passed_at TEXT NOT NULL
);

-- Schema 91: what a `.3mf` model's file was found to hold of a slicer
-- project's colours (rendering/project_colours.py): `outcome` 'colours',
-- the print uses two or more, listed in model_colours; 'one', a slicer
-- project whose print uses fewer; 'none', no slicer project; 'unreadable',
-- with `detail` saying why. No row: not read yet, which Refresh library's
-- Colours stage reads and the thumbnails read as they draw. In this
-- database, as a verdict is: it costs a read of the file to make again.
-- model_file_changed deletes both, so a changed file is read again.
-- `read_again` (schema 102): the Colours stage reads the file again, since
-- the code reads more of it now, and its colours show until then.
CREATE TABLE IF NOT EXISTS model_colour_readings (
    model_id INTEGER PRIMARY KEY REFERENCES models(id) ON DELETE CASCADE,
    outcome TEXT NOT NULL CHECK (outcome IN ('colours', 'one', 'none', 'unreadable')),
    detail TEXT NOT NULL DEFAULT '',
    read_at TEXT NOT NULL,
    read_again INTEGER NOT NULL DEFAULT 0
);
-- Each filament the print uses, by its place in the file's list (`slot`,
-- from 1): `code` '#RRGGBB'; `others`, a multi-colour filament's other
-- colours, space-separated; the file's `material` and `filament` name;
-- `plates`, comma-separated, '' in a project with none; `together`, the
-- group of colours printed together on one object, NULL for a colour only
-- ever printed apart; `opacity` (schema 102), 0 to 1, NULL when the file
-- does not say.
CREATE TABLE IF NOT EXISTS model_colours (
    model_id INTEGER NOT NULL REFERENCES models(id) ON DELETE CASCADE,
    slot INTEGER NOT NULL,
    code TEXT NOT NULL,
    others TEXT NOT NULL DEFAULT '',
    material TEXT NOT NULL DEFAULT '',
    filament TEXT NOT NULL DEFAULT '',
    plates TEXT NOT NULL DEFAULT '',
    together INTEGER,
    opacity REAL,
    PRIMARY KEY (model_id, slot)
) WITHOUT ROWID;

-- Schema 92: colour templates, a set of picks for one model saved from
-- its colours pop-up, one set for the installation: `name` '' shows its
-- colours' names in its place; `made_by` may change or delete it, as any
-- admin may; `printed_at`, when Printed was last ticked, NULL while it is
-- not. On the model's id, so a template follows its file as its marks do,
-- and goes with it. `from_print_job_id` and `from_print_saved` (schema
-- 93): a template a saved print added, "From a print", and when that
-- print's file was saved, which it keeps when the print's file goes.
CREATE TABLE IF NOT EXISTS colour_templates (
    id INTEGER PRIMARY KEY,
    model_id INTEGER NOT NULL REFERENCES models(id) ON DELETE CASCADE,
    name TEXT NOT NULL DEFAULT '',
    made_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    made_at TEXT NOT NULL,
    printed_at TEXT,
    from_print_job_id INTEGER REFERENCES print_jobs(id) ON DELETE SET NULL,
    from_print_saved TEXT
);
CREATE INDEX IF NOT EXISTS idx_colour_templates_model ON colour_templates(model_id);
CREATE INDEX IF NOT EXISTS idx_colour_templates_made_by ON colour_templates(made_by);
-- A template's pick for each of the file's colours, by its `slot`, with
-- the file's colour then (`file_code`, '#RRGGBB' and a split filament's
-- others after a space), which tells a template made for an earlier
-- version of the file. `filament_id` is Spoolman's, NULL for no pick;
-- `colours`, `brand`, `name` and `material` are its copy, so a filament
-- deleted in Spoolman still shows: `colours` as 'RRGGBB:opacity',
-- space-separated. `opacity` (schema 102) is the one set on the 3D view
-- for a filament, NULL for none: a colour with no filament has its own
-- in `colours`.
CREATE TABLE IF NOT EXISTS colour_template_picks (
    template_id INTEGER NOT NULL REFERENCES colour_templates(id) ON DELETE CASCADE,
    slot INTEGER NOT NULL,
    file_code TEXT NOT NULL,
    filament_id INTEGER,
    colours TEXT NOT NULL DEFAULT '',
    brand TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    material TEXT NOT NULL DEFAULT '',
    opacity REAL,
    PRIMARY KEY (template_id, slot)
) WITHOUT ROWID;

-- Schema 93: each filament a sliced 3MF's parts used, by its number in
-- the project it was sliced from (`slot`, as model_colours numbers a
-- project's colours), with its colour ('#RRGGBB'), material and profile
-- name (rendering/gcode3mf_metadata.py). Rebuilt with its job.
CREATE TABLE IF NOT EXISTS print_job_filaments (
    print_job_id INTEGER NOT NULL REFERENCES print_jobs(id) ON DELETE CASCADE,
    slot INTEGER NOT NULL,
    colour TEXT NOT NULL DEFAULT '',
    material TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (print_job_id, slot)
) WITHOUT ROWID;
-- A sliced file whose colours were given to the project it was found to
-- be of: a template "From a print" added, or one with its colours there
-- already. Once for a print, so a template a person deleted is not added
-- again; a file read again, or a project gone, is given again
-- (execution/print_colours.py).
CREATE TABLE IF NOT EXISTS print_job_projects (
    print_job_id INTEGER PRIMARY KEY REFERENCES print_jobs(id) ON DELETE CASCADE,
    model_id INTEGER NOT NULL REFERENCES models(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_print_job_projects_model ON print_job_projects(model_id);

-- Also caches a unit's expensive EXACT extracted size
-- (planning/freespace.py's _exact_extracted_size - real archive
-- listing/extraction, including recursing into nested archives) under
-- the same (unit_id, fingerprint) row the hash cache already keys by -
-- this, by real archive extraction subprocess calls, is the bottleneck
-- of a pre-check against unchanged data. NULL until the exact
-- computation has actually succeeded once for this exact fingerprint -
-- never populated from the ratio-based guess, which is already cheap
-- and needs no caching. exact_extracted_bytes is reset to NULL whenever
-- the hash cache itself is refreshed (see upsert_source_hash_cache) - a
-- changed fingerprint invalidates BOTH cached values together, since
-- they're both properties of the same content snapshot.
CREATE TABLE IF NOT EXISTS source_hash_cache (
    unit_id TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    computed_at TEXT NOT NULL,
    exact_extracted_bytes INTEGER
);

-- `status` is one column rather than a `disabled` flag for the reason
-- printers.status is one column (see its note): the states are exclusive, and
-- two flags can express a combination that means nothing. An account that
-- cannot log in is disabled, whatever the reason (schema 31).
--
-- `pack_view` (schema 38): how this account draws the pack list, NULL meaning
-- the grid. On the ACCOUNT, where the sort is on the session: a layout is a
-- standing preference, so it follows the account to every machine and
-- outlives a logout.
--
-- `theme` (schema 63): the name of the theme this account's pages are drawn
-- in, NULL meaning *Same as this computer*. No CHECK, unlike pack_view: the
-- themes are a list in the code (webui/themes.py), so a theme added later
-- needs no migration, and a name since taken off the list reads as NULL does.
--
-- `date_format` (schema 66): how this account's pages write a date, NULL
-- meaning as the browser does. A name from webui/date_formats.py's list,
-- unchecked here, as `theme` is.
--
-- `filament_view` (schema 81): how this account draws the Filaments page,
-- NULL meaning the List, 'colour' By color family. On the account, as
-- `pack_view` is.
--
-- `printer_view`, `printer_group` and `printer_time` (schema 89): how this
-- account draws the Printers page, NULL meaning cards, by location, with the
-- time left. What it can group by is a list in the code
-- (webui/printer_list.py), so `printer_group` has no CHECK, as `theme` has
-- none.
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    display_name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    role TEXT NOT NULL DEFAULT 'viewer' CHECK (role IN ('admin', 'viewer')),
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
    pack_view TEXT CHECK (pack_view IN ('grid', 'list')),
    theme TEXT,
    date_format TEXT,
    filament_view TEXT CHECK (filament_view IN ('list', 'colour')),
    printer_view TEXT CHECK (printer_view IN ('cards', 'list')),
    printer_group TEXT,
    printer_time TEXT CHECK (printer_time IN ('left', 'eta')),
    setup_step TEXT
);

CREATE TABLE IF NOT EXISTS user_marks (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('favorite', 'wishlist')),
    pack_id INTEGER REFERENCES packs(id) ON DELETE CASCADE,
    model_id INTEGER REFERENCES models(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    CHECK ((pack_id IS NOT NULL) + (model_id IS NOT NULL) = 1)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_user_marks_pack
    ON user_marks(user_id, kind, pack_id) WHERE pack_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_user_marks_model
    ON user_marks(user_id, kind, model_id) WHERE model_id IS NOT NULL;

-- `sort` (schema 36): the pack list's order this session last chose -
-- library_db.normalize_sort's canonical form, NULL for the default. Here,
-- beside the session, because its life is the session's: it goes with a
-- logout (the row goes) and survives a restart. `token_hash` (schema 83):
-- the SHA-256 hex of the browser's cookie (users.session_key), not the
-- cookie, so no file holding the database holds a way in: a copy, an
-- Export, or a copy made by something else.
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    sort TEXT
);

-- Schema version 26. One row per client computer paired with an account
-- (architecture.md, "Client computers and API keys"). key_hash is the
-- SHA-256 hex of a random key that was shown to the helper once and is
-- stored nowhere, as a session's token is (sessions.token_hash).
-- paired_at moves when a re-pairing overwrites the entry's key;
-- created_at stays the entry's own birth. The UNIQUE constraint also
-- serves as the index on user_id that SQLite would not create by itself.
-- Its id is never given again (schema 85, AUTOINCREMENT): a browser's
-- choice on the Computers page and the relay's link name a computer by id, in
-- memory where no foreign key reaches, and a computer paired after the
-- highest-numbered one was revoked would take them over.
CREATE TABLE IF NOT EXISTS client_computers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL COLLATE NOCASE,
    key_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    paired_at TEXT NOT NULL,
    last_seen_at TEXT,
    last_seen_ip TEXT,
    -- Schema 31. NULL means the key still works. Set when the account
    -- that paired it is disabled: the entry survives with its name and
    -- its last-seen time, and the key it was issued matches nothing until
    -- the helper pairs again. A timestamp rather than a flag because
    -- "when did this stop working" is the question a viewer staring at a
    -- dead helper actually has. key_hash is NEVER altered - revoked_at is
    -- the only thing consulted.
    revoked_at TEXT,
    -- Schema 77. The helper this computer last said it runs: its version,
    -- platform ("windows" or "linux", a helper that names none being a Windows
    -- one) and build time (empty from an old one), as its waits report them, so
    -- a computer whose helper is not running still says what it ran, and an
    -- older one is told. NULL until its first wait since.
    helper_version TEXT,
    helper_platform TEXT,
    helper_built_at TEXT,
    UNIQUE (user_id, name)
);

-- Schema 73. A slicer someone has seen open a model through the helper: one
-- row a slicer, by the id the helper reports it under ("bambustudio"), for
-- the whole server - every computer's Bambu Studio is the same program.
-- Ticked and unticked on the Computers page; each helper's tray says "not yet
-- tested" of the others. It used to be a list built into the helper, which
-- only a new build could change. Schema 76: one tick a slicer AND platform
-- - a slicer tested on Windows is not tested on Linux, where Flathub and
-- Snap start it differently - the ticks before it being Windows'. Schema
-- 80: a Mac's too.
CREATE TABLE IF NOT EXISTS tested_slicers (
    slicer_id TEXT NOT NULL,
    platform TEXT NOT NULL DEFAULT 'windows' CHECK (platform IN ('windows', 'linux', 'darwin')),
    marked_at TEXT NOT NULL,
    marked_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    PRIMARY KEY (slicer_id, platform)
);
-- A deleted account's ticks stay, by nobody: the index is what that
-- lookup reads, as every column leading to an account has one.
CREATE INDEX IF NOT EXISTS idx_tested_slicers_marked_by
    ON tested_slicers(marked_by) WHERE marked_by IS NOT NULL;

-- Schema version 26. A pairing in progress: a helper asked for it, a
-- logged-in user approves it, and the helper's next poll deletes it in
-- the same transaction that creates (or re-keys) its client_computers
-- row. replace_computer_id cascades on purpose: if the entry chosen for
-- overwrite is revoked first, the pairing goes with it, so the key is
-- never quietly issued to someone else instead.
CREATE TABLE IF NOT EXISTS computer_pairings (
    id INTEGER PRIMARY KEY,
    device_code_hash TEXT NOT NULL UNIQUE,
    user_code TEXT NOT NULL UNIQUE,
    computer_name TEXT NOT NULL,
    requested_ip TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    approved_user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
    replace_computer_id INTEGER REFERENCES client_computers(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_computer_pairings_approved_user
    ON computer_pairings(approved_user_id) WHERE approved_user_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_computer_pairings_replace
    ON computer_pairings(replace_computer_id) WHERE replace_computer_id IS NOT NULL;

-- Schema version 13, widened at 14. A pack's own image, as opposed to
-- the model thumbnail it borrows when it has none (architecture.md,
-- "Pack covers"). Keyed by pack rather than carried as columns on `packs`,
-- exactly like thumbnails/thumbnail_failures are keyed by model: no row
-- means no cover, which is the common case and costs nothing to store.
--
-- `relative_path` points at a file INSIDE the pack and is never copied or
-- moved - the image already sits there. `source` is what makes an admin's
-- choice durable: reconcile re-derives every OTHER value on every run and
-- must never overwrite 'admin'. The four automatic values are the rules in
-- execution/covers.py, in the order they fire, and they are kept distinct
-- rather than collapsed to one because "the only image in the pack" and
-- "the first of forty-eight" are different levels of confidence - which is
-- exactly what someone reviewing arbitrary picks later would want to
-- select on. `source_sha1` exists for one measured reason: 46 packs of one
-- library's 246 contain the same byte-identical `logo.jpeg`, a vendor logo
-- that the only-image rule would otherwise make 46 packs' cover.
--
-- generated_at is NULL between detection and render - reconcile records
-- what it found, the cover backfill renders it later, the same split as
-- models and their thumbnails. The rendered bytes live in
-- images.pack_cover_images and generated_at is what says whether they
-- exist; the two are written in one transaction, so a NULL here means "not
-- rendered" with no second place to check.
--
-- Schema version 18. `video_path` names the VIDEO a 'video' cover was
-- rendered from, relative to the pack root, and is NULL for every other
-- source. `relative_path` still names an image either way - the poster
-- frame, for a video cover - so everything that reads a cover back
-- (the card grid, /cover, /cover/full, the render) carries on knowing
-- only about images.
--
-- `source_sha1` for a 'video' row is the sha1 of the VIDEO, not of the
-- poster: the shared-cover sweep exists to catch one vendor's file
-- reused across unrelated packs, which is a fact about the source, and
-- hashing our own generated poster would let a re-render break the
-- match.
CREATE TABLE IF NOT EXISTS pack_covers (
    pack_id INTEGER PRIMARY KEY REFERENCES packs(id) ON DELETE CASCADE,
    relative_path TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('named', 'only_image', 'first_image', 'deep_image', 'video', 'admin')),
    source_sha1 TEXT NOT NULL,
    generated_at TEXT,
    video_path TEXT
);

-- Schema version 15. What an archive promised and the extraction did
-- not deliver (architecture.md, "Partial extraction"). A pack is
-- PARTIAL exactly when it has rows here - deliberately no flag column
-- beside it, because a flag and a list are two things that can disagree
-- about the same fact.
--
-- These rows are a record of what one extraction did, NOT a statement
-- about what is on disk now, which is why execution/reconcile.py leaves
-- them alone: a file that was never extracted cannot turn up in a walk,
-- so a reconcile pass has nothing to say about it either way.
--
-- `reason` separates the two shapes measured on the real tools:
-- 'absent' (unrar deletes what fails its checksum) and 'checksum' (unzip
-- and 7z leave a full-length file of garbage, which the runner then
-- deletes so it cannot become a `models` row).
CREATE TABLE IF NOT EXISTS pack_missing_files (
    pack_id INTEGER NOT NULL REFERENCES packs(id) ON DELETE CASCADE,
    relative_path TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    reason TEXT NOT NULL CHECK (reason IN ('absent', 'checksum')),
    PRIMARY KEY (pack_id, relative_path)
);

-- Schema version 29. Which `_img_` files the ARCHIVE carried in.
-- `_img_` is the tool's own preview folder, and the code took that to
-- mean it owns every file in one - but an archive can carry one in, and
-- intake keeps it. Original data beats generated data, so the tool has
-- to be able to tell the difference, and the only moment that is
-- certain is intake: afterwards a JPEG in `_img_` may be an author's or
-- one of this tool's own renders from an earlier pass.
--
-- Recorded once, by the runner, from the extracted unit before the
-- runner writes anything of its own there (the video cover's
-- `_img_/<stem>.poster.jpg` is the tool's). A pack that never passed
-- through intake - one reconcile adopted, or a folder arranged by hand
-- - has no rows and behaves exactly as it did before.
--
-- Paths are relative to the pack folder, so `merge_packs` carries them
-- with the folders it moves, and rename and recategorize move a whole
-- pack folder and need nothing.
CREATE TABLE IF NOT EXISTS pack_original_images (
    pack_id INTEGER NOT NULL REFERENCES packs(id) ON DELETE CASCADE,
    relative_path TEXT NOT NULL,
    PRIMARY KEY (pack_id, relative_path)
);

-- Schema 32: what every file in a pack actually holds, so a download can
-- be compared with the library by content rather than by one hash of its
-- archive (architecture.md, "Content signatures"). Written by
-- execution/content_index.py only.
--
-- CRC32 because that is what every zip, 7z and RAR header already
-- carries per file, so an incoming archive can be compared without
-- extracting it; SHA-256 because a CRC32 match is likely, not proven,
-- and a download is only ever deleted on proof. Both come from one read.
--
-- Every file under the pack except macOS metadata, symlinks, and the
-- tool's own `_img_` previews - an image an archive carried into
-- `_img_` (pack_original_images) is content and is here. `mtime_ns` with
-- the size is how a later pass knows a file is unchanged without reading
-- it again.
--
-- Rows hang off pack_id, so a rename or recategorise carries them, and
-- merge_packs re-points them with the models.
CREATE TABLE IF NOT EXISTS pack_files (
    pack_id INTEGER NOT NULL REFERENCES packs(id) ON DELETE CASCADE,
    relative_path TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    crc32 INTEGER NOT NULL,
    sha256 BLOB NOT NULL,
    PRIMARY KEY (pack_id, relative_path)
);
CREATE INDEX IF NOT EXISTS idx_pack_files_content ON pack_files(size_bytes, crc32);
CREATE INDEX IF NOT EXISTS idx_pack_files_sha256 ON pack_files(sha256);
-- Schema 37: a pack's size on disk, answered from the index alone
-- (common.pack_size_sql). The primary key leads with pack_id too, but a
-- sum through it reads every row of the table for the size: 55 ms against
-- 9 ms for the reference library's worst page, 187 ms against 36 ms for
-- the Size sort. About 16 MB at a million files. Here and not in
-- initialize_schema, unlike idx_packs_category: both columns have existed
-- since the table did. Since schema 51 a pack's size is packs.size_bytes
-- and the Size sort reads idx_packs_size; this index serves the writers'
-- re-sum, common.PACK_SIZE_FROM_INDEX_SQL.
CREATE INDEX IF NOT EXISTS idx_pack_files_pack_size ON pack_files(pack_id, size_bytes);
-- Schema 62: the files whose name has no dot - no extension - which the
-- extensions page lists, so it reads these rows and never the whole
-- table: 30 of 944,163 on live, where the scan was 0.85 s of the page's
-- 0.95 s. The expression is pack_files.NAME_WITHOUT_EXTENSION_SQL, word
-- for word, which is what lets a query use the index. Built-in
-- deterministic functions only, so SQLite keeps it as rows are written:
-- no writer has to know.
CREATE INDEX IF NOT EXISTS idx_pack_files_no_ext ON pack_files(pack_id)
    WHERE instr(substr(relative_path, length(rtrim(relative_path, replace(relative_path, '/', ''))) + 1), '.') = 0;
-- Schema 75: the files dated in the future, which the Extensions and
-- dates step lists (pack_files.dated_after) on every draw of the
-- Libraries page: 1,948 of 947,392 on live, where the scan was 0.26 s.
-- The cutoff moves with the clock, so the index is the whole column, not
-- a partial one.
CREATE INDEX IF NOT EXISTS idx_pack_files_mtime ON pack_files(mtime_ns);

-- Schema 33: the other half - what a download in stl_dl holds, file by
-- file, cached per unit so a pre-check over an unchanged download reads
-- nothing. One JSON document per unit, written only by
-- planning/unit_contents.py, which keeps its own fingerprint and per-file
-- mtimes inside it: a folder's own timestamp does not move when a file in
-- it is edited, so a single fingerprint column like source_hash_cache's
-- would go stale for a folder.
CREATE TABLE IF NOT EXISTS source_contents (
    unit_id TEXT PRIMARY KEY,
    document TEXT NOT NULL,
    computed_at TEXT NOT NULL
);

-- Schema 34: each import of a library, and where it got to. Kept in the database
-- rather than in the job slot because it has to outlive the process: pre-check
-- and Run stay refused until an import's content index stage has finished, a
-- paused or interrupted import is resumed from the stage it stopped in, and the
-- page shows the last one after a restart. `stages` is
-- execution/library_import.py's JSON, one object per stage.
--
-- Schema 39: 'stopped' became 'paused', and 'running' kept after the process is
-- gone now means "resume me": the server starts it again at startup, and leaves a
-- paused one paused.
--
-- Schema 44: 'review'. A library's first reading - an import begun while it held
-- no packs, which `review_wanted` records - stops after discovery for an admin to
-- say it is the right library. Nothing resumes it: `reviewed_at` is that admin's
-- answer, and only then does the same import go on to its index. Its packs are
-- hidden from viewers meanwhile (visible_to_viewers_sql).
--
-- Schema 45: `thumbnails_answered_at`. A first reading holds its library's
-- thumbnails, and the wizard's last step asks the admin to start them or keep
-- holding them; this is when they answered. NULL for every import that asked
-- nothing.
--
-- Schema 47: `names_answered_at`. The wizard's Pack names step, between the index
-- and the thumbnails, offers to rename the library's pack folders by the naming
-- rules; this is when the admin answered it. NULL until then, and for every
-- import that is not a first reading. `unattended` (schema 96) is a library added
-- with one press, which nothing stops for a review; `ready_at` is when its packs
-- could be browsed with their covers, and `ready_dismissed_at` when an admin
-- dismissed the line saying so. `rename_packs` (schema 97) is whether it renames
-- the packs by the library's naming rules, as Settings had it when it was
-- started. `cleanup_steps` (schema 98) are the clean-up steps it runs by itself,
-- chosen the same way: their keys, separated by commas. `packs_checked` (schema
-- 99) is how many packs the check before the press found, by which an empty
-- folder is told from a share that is not mounted; `stopped_at` is when the
-- import failed, NULL otherwise.
CREATE TABLE IF NOT EXISTS library_imports (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL CHECK (status IN ('running', 'paused', 'review', 'finished', 'failed')),
    stopped_reason TEXT,
    index_finished_at TEXT,
    stages TEXT NOT NULL,
    started_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    -- Schema 40: the library this import is of. NULL for every import made
    -- while there was one library. Repeated as an _ensure_column in
    -- initialize_schema.
    folder_id INTEGER REFERENCES library_folders(id),
    review_wanted INTEGER NOT NULL DEFAULT 0,
    reviewed_at TEXT,
    reviewed_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    thumbnails_answered_at TEXT,
    thumbnails_answered_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    names_answered_at TEXT,
    names_answered_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    unattended INTEGER NOT NULL DEFAULT 0,
    ready_at TEXT,
    ready_dismissed_at TEXT,
    rename_packs INTEGER NOT NULL DEFAULT 0,
    cleanup_steps TEXT NOT NULL DEFAULT '',
    packs_checked INTEGER NOT NULL DEFAULT 0,
    stopped_at TEXT
);
-- Schema 97: what adding a library changed on its share, one row a
-- change (library_db/import_changes.py). Paths are inside the library.
-- Schema 98: `kind` is what was changed - a pack, a folder, a file, an
-- archive - and `size_bytes` what a deletion freed. A row is written
-- before its change is made, and `settled` once it was.
CREATE TABLE IF NOT EXISTS import_changes (
    id INTEGER PRIMARY KEY,
    import_id INTEGER NOT NULL REFERENCES library_imports(id) ON DELETE CASCADE,
    changed_at TEXT NOT NULL,
    step TEXT NOT NULL,
    action TEXT NOT NULL,
    pack_id INTEGER REFERENCES packs(id) ON DELETE SET NULL,
    path TEXT NOT NULL,
    became TEXT,
    reason TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'pack',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    settled INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_import_changes_import ON import_changes(import_id, step);
CREATE INDEX IF NOT EXISTS idx_import_changes_pack_id ON import_changes(pack_id) WHERE pack_id IS NOT NULL;
-- Schema 99: the libraries waiting to be added, with what the press
-- chose (library_db/adding_line.py).
CREATE TABLE IF NOT EXISTS library_line (
    folder_id INTEGER PRIMARY KEY REFERENCES library_folders(id) ON DELETE CASCADE,
    asked_at TEXT NOT NULL,
    asked_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    draw_thumbnails INTEGER NOT NULL DEFAULT 1,
    rename_packs INTEGER NOT NULL DEFAULT 0,
    cleanup_steps TEXT NOT NULL DEFAULT '',
    packs_checked INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_library_line_asked_by ON library_line(asked_by) WHERE asked_by IS NOT NULL;
-- Schema 104: packs moved to another library (library_db/pack_moves.py), a
-- row for each move and one for each of its packs. `category` is the one an
-- admin chose for all the packs, NULL where each keeps its own.
CREATE TABLE IF NOT EXISTS pack_moves (
    id INTEGER PRIMARY KEY,
    to_folder_id INTEGER NOT NULL REFERENCES library_folders(id) ON DELETE CASCADE,
    category TEXT,
    state TEXT NOT NULL DEFAULT 'waiting'
        CHECK (state IN ('waiting', 'running', 'paused', 'finished', 'stopped')),
    -- Why the tool paused it, in a sentence; '' where an admin did.
    paused_for TEXT NOT NULL DEFAULT '',
    asked_at TEXT NOT NULL,
    asked_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    started_at TEXT,
    -- When it was over, and (schema 105) when its result was taken out of
    -- the panel, which lists it until then, through a restart too.
    ended_at TEXT,
    dismissed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_pack_moves_to_folder_id ON pack_moves(to_folder_id);
CREATE INDEX IF NOT EXISTS idx_pack_moves_asked_by ON pack_moves(asked_by) WHERE asked_by IS NOT NULL;
-- What the pack was called and where it was when it was asked for: its own
-- row can be renamed, moved or deleted while it waits. `new_name` is the
-- name chosen for it in the other library, NULL for the one it has.
-- `to_read` (schema 106) is the path of a folder that was no pack yet, in a
-- category that moves whole: the move makes it a pack first, which it then is,
-- with a `pack_id`, and `to_read` NULL.
CREATE TABLE IF NOT EXISTS pack_move_packs (
    id INTEGER PRIMARY KEY,
    move_id INTEGER NOT NULL REFERENCES pack_moves(id) ON DELETE CASCADE,
    pack_id INTEGER REFERENCES packs(id) ON DELETE SET NULL,
    name TEXT NOT NULL,
    from_folder_id INTEGER REFERENCES library_folders(id) ON DELETE SET NULL,
    from_category TEXT,
    new_name TEXT,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'waiting' CHECK (state IN ('waiting', 'moved', 'stays')),
    -- Why it stays, or what the move of it left to say.
    note TEXT NOT NULL DEFAULT '',
    ended_at TEXT,
    -- What is being done with its folders, written before it is done, for
    -- the next start to finish or to undo (execution/move_packs.py):
    -- where it was, its copy under a hidden name, its new place, and the
    -- old folder under a hidden name. `copied` is each file copied, with
    -- the size and the date it had, as JSON.
    step TEXT NOT NULL DEFAULT '' CHECK (step IN ('', 'copy', 'exchange', 'delete')),
    from_path TEXT,
    copy_path TEXT,
    to_path TEXT,
    old_path TEXT,
    copied TEXT,
    to_read TEXT
);
CREATE INDEX IF NOT EXISTS idx_pack_move_packs_move ON pack_move_packs(move_id, state);
CREATE INDEX IF NOT EXISTS idx_pack_move_packs_pack_id ON pack_move_packs(pack_id) WHERE pack_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_pack_move_packs_from_folder_id
    ON pack_move_packs(from_folder_id) WHERE from_folder_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_pack_move_packs_step ON pack_move_packs(step) WHERE step != '';
-- Schema 106: the category folders that a move of whole categories empties, by
-- the library each is in and its name there. A folder is removed once the move
-- has come to the last pack in it, if nothing else is in it.
CREATE TABLE IF NOT EXISTS pack_move_folders (
    id INTEGER PRIMARY KEY,
    move_id INTEGER NOT NULL REFERENCES pack_moves(id) ON DELETE CASCADE,
    folder_id INTEGER NOT NULL REFERENCES library_folders(id) ON DELETE CASCADE,
    category TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'waiting' CHECK (state IN ('waiting', 'removed', 'stays'))
);
CREATE INDEX IF NOT EXISTS idx_pack_move_folders_move ON pack_move_folders(move_id);
CREATE INDEX IF NOT EXISTS idx_pack_move_folders_folder_id ON pack_move_folders(folder_id);
-- Partial, like idx_pack_tags_created_by: a deleted account leaves NULL,
-- and the ON DELETE SET NULL above is what needs the index.
CREATE INDEX IF NOT EXISTS idx_library_imports_started_by
    ON library_imports(started_by) WHERE started_by IS NOT NULL;

-- Schema 40: the libraries. A library is one share of models. omnichest3d/library_folders.py is the
-- one module that says what they are. `path` is stored as configured and never resolved, as
-- packs.stl_out_path is, or the prefix match that gives a pack its library would miss. One the
-- configuration stops naming is set aside (`set_aside_at`), and its packs keep their rows; one
-- removed on the Settings page while it holds no pack is deleted. Its id is never given again
-- (schema 82, AUTOINCREMENT): a pre-check's or a pack set's Library choice, a Clean-up look's
-- record and a page's address all name a library by id, and a new library taking a removed one's id
-- would take those too. `read_only` and `unavailable_since` are what library_folders.state last
-- found, kept so a page can say since when. `thumbnails_held_at` (schema
-- 42) is an admin's hold on the library's thumbnails: the backfill passes over it until it is
-- released - the Libraries page calls it paused. `thumbnails_started_at` (schema 60) is when an
-- admin last started them: the backfill renders one library at a time, in that order, a library
-- never started in the order it was added. `forgotten_at` (schema 43) is when an admin took every
-- row it held out of the database; nothing but its own import walks it again, and that import
-- clears it. Their indexes are made in the ladder, after the columns.
--
-- Schema 47: `name_rules`, the naming rules an admin left switched on for renaming its packs, a
-- JSON list of naming.NameRule values. NULL is the defaults, which are never stored:
-- planning/pack_renames.DEFAULT_RULES says what they are.
--
-- Schema 52: what counts as junk in the library. `junk_rules` is the kinds an admin left switched
-- on, a JSON list of execution.junk.JunkKind values, NULL for the defaults (junk.DEFAULT_KINDS),
-- never stored; `modelless_packs` is what happens to a pack holding no model - 'delete', 'review'
-- or 'keep' - NULL for the default, 'review'.
--
-- Schema 78: `share_address`, the share the library is on as the computers with a helper open it,
-- smb://server/share (omnichest3d/share_address.py); NULL until an admin sets it. Repeated as an
-- _ensure_column in initialize_schema. A comment inside the table's definition, before its last
-- column, made SQLite's DROP COLUMN of that column fail.
CREATE TABLE IF NOT EXISTS library_folders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL,
    origin TEXT NOT NULL CHECK (origin IN ('environment', 'page')),
    read_only INTEGER NOT NULL DEFAULT 0,
    unavailable_since TEXT,
    set_aside_at TEXT,
    added_at TEXT NOT NULL,
    added_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    thumbnails_held_at TEXT,
    thumbnails_held_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    thumbnails_started_at TEXT,
    forgotten_at TEXT,
    forgotten_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    name_rules TEXT,
    junk_rules TEXT,
    modelless_packs TEXT CHECK (modelless_packs IN ('delete', 'review', 'keep')),
    share_address TEXT
);
CREATE INDEX IF NOT EXISTS idx_library_folders_added_by
    ON library_folders(added_by) WHERE added_by IS NOT NULL;

-- Schema 53: what an admin chose for a pair of packs on the Duplicates
-- page, where the page's proposal was not it. `pair` is the pair as
-- execution.duplicate_pairs.Pair.key says it - its kind and both sides,
-- whichever is first - so a choice holds for the pair it was made on and no
-- other; `goes` is the side that goes, 'a' the one that sorts first in the
-- key, or 'neither'. A look that no longer finds the pair deletes its row,
-- and a pack removed takes the rows naming it.
CREATE TABLE IF NOT EXISTS duplicate_choices (
    pair TEXT PRIMARY KEY,
    folder_id INTEGER NOT NULL REFERENCES library_folders(id) ON DELETE CASCADE,
    pack_a INTEGER NOT NULL REFERENCES packs(id) ON DELETE CASCADE,
    pack_b INTEGER NOT NULL REFERENCES packs(id) ON DELETE CASCADE,
    goes TEXT NOT NULL CHECK (goes IN ('a', 'b', 'neither')),
    chosen_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    chosen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_duplicate_choices_folder ON duplicate_choices(folder_id);
CREATE INDEX IF NOT EXISTS idx_duplicate_choices_pack_a ON duplicate_choices(pack_a);
CREATE INDEX IF NOT EXISTS idx_duplicate_choices_pack_b ON duplicate_choices(pack_b);
CREATE INDEX IF NOT EXISTS idx_duplicate_choices_chosen_by
    ON duplicate_choices(chosen_by) WHERE chosen_by IS NOT NULL;

-- Schema 54: the model kinds - constants.MODEL_EXTS - this database's
-- models rows were last made for. When the code counts a kind it did
-- not, every file of that kind the content index has read gets its
-- models row at the next start (_sync_model_kinds), as the next reading
-- of its pack would give it, without that reading.
CREATE TABLE IF NOT EXISTS model_kinds (
    ext TEXT PRIMARY KEY
);

-- Schema 39: the long jobs that resume after a restart and have no table of
-- their own to say so - the thumbnail backfill, today. A row is work owed:
-- 'running' is started again when the server starts. 'paused' was the
-- backfill's own pause, which schema 60 turned into every library's
-- thumbnails held: nothing writes it now. No row is nothing owed - the job
-- finished its list, or failed, and failed work is never started again by
-- itself. Schema 64: when each of a library's clean-up steps last acted, and
-- when one was skipped - a row per library and step, written by the step's
-- action and by Skip (library_db/cleanup.py). `step` is a key of
-- webui/cleanup.py's list, unchecked here, as users.theme is. Schema 68:
-- ran_at, when the step's action last ran to its end - acted_at says when
-- one last ran at all, stopped or not.
CREATE TABLE IF NOT EXISTS library_cleanup (
    folder_id INTEGER NOT NULL REFERENCES library_folders(id) ON DELETE CASCADE,
    step TEXT NOT NULL,
    acted_at TEXT,
    skipped_at TEXT,
    ran_at TEXT,
    PRIMARY KEY (folder_id, step)
);

-- Schema 94: when each library is looked through and its clean-up checks run
-- by themselves (library_db/schedules.py). The defaults are what every
-- library starts with. `look_from` and `checks_from` are the moment the last
-- turn was taken or the choice made: an hour that came before is past.
-- `checked_state` is a digest of what the library held as its checks last
-- ran, and `checked_at` when that was. A Docker install makes a row for each
-- library; elsewhere nothing starts by itself, and the table stays empty.
-- Schema 95: `watched`, whether the library is watched for changes, which
-- each is until an admin switches it off.
CREATE TABLE IF NOT EXISTS library_schedules (
    folder_id INTEGER PRIMARY KEY REFERENCES library_folders(id) ON DELETE CASCADE,
    look_every TEXT NOT NULL DEFAULT 'weekly' CHECK (look_every IN ('never', 'daily', 'weekly', 'monthly')),
    look_weekday INTEGER NOT NULL DEFAULT 6 CHECK (look_weekday BETWEEN 0 AND 6),
    look_monthday INTEGER NOT NULL DEFAULT 1 CHECK (look_monthday BETWEEN 1 AND 28),
    look_hour INTEGER NOT NULL DEFAULT 2 CHECK (look_hour BETWEEN 0 AND 23),
    look_from TEXT NOT NULL,
    checks_every TEXT NOT NULL DEFAULT 'nightly' CHECK (checks_every IN ('never', 'nightly')),
    checks_hour INTEGER NOT NULL DEFAULT 3 CHECK (checks_hour BETWEEN 0 AND 23),
    checks_from TEXT NOT NULL,
    checked_state TEXT,
    checked_at TEXT,
    watched INTEGER NOT NULL DEFAULT 1 CHECK (watched IN (0, 1))
);

-- Schema 87: what each library held as each month ended, a row for each
-- kind of file (library_db/statistics.py, FILE_KINDS), for its statistics
-- page's growth: the tool keeps no date of a file's arriving or leaving.
-- `month` is YYYY-MM by the server's clock, and the newest month's rows
-- are written over once a day until it ends. The earliest rows are what
-- the library held when its counting started, under the month before that
-- one, so every month's change is its rows less the month's before it;
-- they alone say when, in `started_at`. `approximate`: worked out from
-- older totals, not counted at the time. No row says when it was written:
-- the daily copy of the database is skipped when nothing has changed
-- (database_copies.content_digest), and a library counted again unchanged
-- is no change.
CREATE TABLE IF NOT EXISTS library_totals (
    folder_id INTEGER NOT NULL REFERENCES library_folders(id) ON DELETE CASCADE,
    month TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('models', 'images', 'print_files', 'other_files')),
    files INTEGER NOT NULL,
    size_bytes INTEGER NOT NULL,
    started_at TEXT,
    approximate INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (folder_id, month, kind)
);

CREATE TABLE IF NOT EXISTS resumable_jobs (
    name TEXT PRIMARY KEY,
    state TEXT NOT NULL CHECK (state IN ('running', 'paused')),
    updated_at TEXT NOT NULL,
    updated_by INTEGER REFERENCES users(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_resumable_jobs_updated_by
    ON resumable_jobs(updated_by) WHERE updated_by IS NOT NULL;

-- Schema 35: what the Settings page saved, one row per setting ever saved
-- there (omnichest3d/settings.py). A setting with no row takes the value
-- its OMNICHEST_* variable or its default gives; a saved one wins over
-- both. `value` is text because each setting parses its own; `updated_by`
-- says who, for the page.
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    updated_by INTEGER REFERENCES users(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_settings_updated_by
    ON settings(updated_by) WHERE updated_by IS NOT NULL;

-- Schema version 21. What was PRINTED (architecture.md,
-- "The print archive"). One row per sliced job file
-- found under a configured print archive root, read by
-- rendering/gcode_metadata.py or, for a resin job, rendering/pwmx_metadata.py.
--
-- A print job is NOT a model and deliberately not a `models` row: it is
-- evidence that a model *was printed*, on a named machine, with recorded
-- settings, at a measurable cost. `.gcode` stays out of MODEL_EXTS for the
-- reasons beside MODEL_EXTS in constants.py.
--
-- The columns are exactly `PrintJobMetadata`'s named fields, one for one.
-- Naming half of them and leaving the rest to `settings_json` would
-- invite "why is nozzle a column and perimeters not", and the answer
-- would be nothing better than which ones happened to be picked -
-- whereas the reader already made that judgement once, against the real
-- archive.
--
-- `path` is absolute and UNIQUE: it is the identity of a job, and
-- `(size_bytes, modified_at)` beside it is the re-read key, so an
-- unchanged file is not opened again while its picture is there.
--
-- `picture_at` (schema 103) is the moment the job's picture in
-- images.print_job_previews was made, '' for a file that carries no picture,
-- and NULL when neither is known. The two files can come apart, as they do
-- when the library is restored without its pictures, and this is how the next
-- scan knows that a picture is missing.
--
-- `settings_json` is the WHOLE profile - 386 keys in a PrusaSlicer file,
-- ~11 KB, or the 21 fields a `.pwmx` header states - kept so the named
-- columns stay a convenience rather than a ceiling. NULL for the 3% of
-- real gcode files that carry no profile at all.
--
-- `technology` (schema 23) says which kind of machine ran it, in the
-- same two words `packs.print_technology` uses, the first two of
-- `printers.printer_type`'s. It defaults to 'fdm' rather than being
-- nullable because every row that existed before the column did came
-- from a `.gcode`, which is a fact about this archive and not a guess.
--
-- `material_cm3/_g/_cost` were `filament_*` until a resin job needed
-- them (schema 23). A millilitre and a cubic centimetre are the same
-- quantity, so the columns were right and only the names were lying -
-- and the totals line on /prints adds them up across a mixed archive.
-- `filament_mm` kept its name: a length of filament is filament.
CREATE TABLE IF NOT EXISTS print_jobs (
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    size_bytes INTEGER NOT NULL,
    modified_at TEXT NOT NULL,
    read_at TEXT NOT NULL,
    slicer TEXT,
    print_seconds INTEGER,
    filament_mm REAL,
    material_cm3 REAL,
    material_g REAL,
    material_cost REAL,
    printer_id INTEGER REFERENCES printers(id) ON DELETE SET NULL,
    printer_profile TEXT,
    printer_model TEXT,
    nozzle_mm REAL,
    gcode_flavor TEXT,
    bed_shape TEXT,
    max_print_height_mm REAL,
    print_profile TEXT,
    layer_height_mm REAL,
    first_layer_height_mm REAL,
    infill_percent REAL,
    infill_pattern TEXT,
    perimeters INTEGER,
    supports INTEGER,
    vase_mode INTEGER,
    filament_profile TEXT,
    filament_type TEXT,
    filament_vendor TEXT,
    filament_colour TEXT,
    nozzle_temp_c INTEGER,
    bed_temp_c INTEGER,
    objects_complete INTEGER NOT NULL DEFAULT 1,
    settings_json TEXT,
    technology TEXT NOT NULL DEFAULT 'fdm' CHECK (technology IN ('resin', 'fdm')),
    picture_at TEXT
);

-- Schema version 21. What was on the plate, and what in the library it
-- turned out to be.
--
-- TWO AXES, TWO COLUMNS (schema 22). `link_state` says WHAT was
-- decided; `confirmed_at` says WHETHER A PERSON decided it. They were
-- one column until building the WebUI chooser proved they could not be:
-- "a person looked at 1,272 candidates and said none of these" is a
-- person's answer whose outcome is "no pack", and a single column that
-- spends its 'confirmed' value on the person-axis has nowhere to put
-- it. Worse, it did not fail loudly - the trigger below silently
-- downgraded the row and the next linking pass re-offered it.
--
-- `link_state`, the outcome:
--   'unique'    - exactly one pack, either by name or by containment
--   'ambiguous' - several packs matched; nothing is linked on purpose
--   'unmatched' - no pack matched, which for 31% of the real names is
--                 the correct and permanent answer (parts the user drew
--                 in CAD)
--   'confirmed' - LEGACY, schema 21 only. The migration rewrites every
--                 one of these onto the two axes; the CHECK still
--                 accepts it because narrowing a CHECK means rebuilding
--                 the table, and nothing writes it any more.
--
-- `confirmed_at`, the provenance: NULL means this tool worked it out
-- and may work it out again; a timestamp means a person answered and no
-- pass gets to overrule them.
--
-- The reason 'ambiguous' exists at all is `Base.stl`, which matches
-- **1,272 packs** in one library. A print job attached to the wrong pack
-- is the wrong-success this project refuses everywhere else, so only a
-- unique match links itself.
--
-- UNIQUE(print_job_id, name) is a real invariant, not a convenience: the
-- reader folds a repeated object into one row with a `copies` count, so
-- a plate cannot name the same thing twice. It is also what lets an
-- upsert carry a person's `confirmed` link across a re-slice.
--
-- NO CHECK PAIRS `link_state` WITH `pack_id`, however much the invariant
-- deserves one. Measured on sqlite 3.46.1: `ON DELETE SET NULL` fires
-- the CHECK, so `CHECK ((link_state IN ('unique','confirmed')) =
-- (pack_id IS NOT NULL))` makes deleting a pack fail outright with an
-- IntegrityError. The trigger below keeps the same invariant true the
-- other way round - by correcting the state rather than by forbidding
-- the delete.
CREATE TABLE IF NOT EXISTS print_job_objects (
    id INTEGER PRIMARY KEY,
    print_job_id INTEGER NOT NULL REFERENCES print_jobs(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    copies INTEGER NOT NULL DEFAULT 1,
    model_id INTEGER REFERENCES models(id) ON DELETE SET NULL,
    pack_id INTEGER REFERENCES packs(id) ON DELETE SET NULL,
    link_state TEXT NOT NULL
        CHECK (link_state IN ('unique', 'confirmed', 'ambiguous', 'unmatched')),
    confirmed_at TEXT,
    UNIQUE (print_job_id, name)
);

-- A pack that goes away takes its link with it, and both columns have
-- to say so - including a person's choice, which is void once the thing
-- they chose does not exist. Verified for real on sqlite 3.46.1 that an
-- `ON DELETE SET NULL` action DOES fire an UPDATE trigger, which is the
-- whole reason this can be a trigger rather than a rule every deleting
-- call site has to remember - the argument the models_fts triggers make.
--
-- TWO CONDITIONS NARROW IT TO A PACK THAT REALLY WENT AWAY, and both
-- were put there by a test rather than by reading:
--   `old.pack_id IS NOT NULL` - without it the trigger also fired on a
--     person recording "none of these", an update that leaves pack_id
--     NULL where it already was, and silently undid them.
--   `new.link_state IS old.link_state` - the FK action writes pack_id
--     and NOTHING ELSE, which is exactly what distinguishes it from
--     every deliberate write. Without this the trigger also fired on
--     the linking pass demoting a stale `unique` to `ambiguous`, and
--     overwrote the answer that pass had just worked out.
--
-- Only `pack_id` drives it. A `models` row can go away on its own
-- (reconcile's re-sync does that routinely) while the pack it belonged
-- to is still there and still the right answer.
-- Replaced in schema 22, so it is dropped first: CREATE TRIGGER IF NOT
-- EXISTS leaves an existing trigger alone, which would have kept the
-- old body forever on every database that already had it.
DROP TRIGGER IF EXISTS print_job_objects_unlinked;
CREATE TRIGGER print_job_objects_unlinked
AFTER UPDATE OF pack_id ON print_job_objects
WHEN old.pack_id IS NOT NULL AND new.pack_id IS NULL
     AND new.link_state IS old.link_state
BEGIN
    UPDATE print_job_objects
    SET link_state = 'unmatched', confirmed_at = NULL
    WHERE id = new.id;
END;

-- Schema 28. One row that matters, `store_id`, equal to the one in
-- images.meta while the two files belong together; and in a copy made
-- by backup_to, `backup_taken_at`. See _reconcile_image_store for what
-- a mismatch means and what is done about it.
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Schema 65: a model's pack, kind and size, so a count or a total over a
-- library's models - the Forget pop-up's, the thumbnails still owed -
-- reads this index alone, 13 MB at Models, rather than every row of the
-- table, 77 MB, read again from the disk once the cache has let it go. In
-- place of idx_models_pack_id, on the pack alone, which it serves
-- wherever that one was used.
CREATE INDEX IF NOT EXISTS idx_models_pack_ext_size ON models(pack_id, ext, size_bytes);
CREATE INDEX IF NOT EXISTS idx_user_marks_pack_id_kind ON user_marks(pack_id, kind);
-- Schema 27. Every foreign-key child column needs an index that LEADS
-- with it, and user_marks.model_id had none: the UNIQUE
-- idx_user_marks_model leads with user_id, so nothing could seek it by
-- model alone. Three things need exactly that - the shared wishlist
-- (which has no user_id, on purpose), the pack page's wishlist column,
-- and the ON DELETE CASCADE from models, which SQLite answers with a
-- child lookup per deleted model inside the write transaction. At 10,000
-- marks on the target library they cost 36 s a page and a 26 s write
-- lock. Partial, like the UNIQUE one: a pack-level mark has no model_id,
-- and `model_id = ?` implies the IS NOT NULL.
CREATE INDEX IF NOT EXISTS idx_user_marks_model_id ON user_marks(model_id, kind) WHERE model_id IS NOT NULL;
-- The same rule for the three other child columns that lacked it, in
-- the same step, so test_every_foreign_key_child_column_leads_an_index
-- can hold it for every table. None costs anything today: printer_id
-- is NULL on every model (so the partial index is empty), nothing
-- writes pack_tags yet, and sessions is small. Without them, deleting a
-- printer would scan every model inside the write transaction. (The
-- pack_tags note there is out of date as of schema 30: the WebUI writes
-- these now.)
CREATE INDEX IF NOT EXISTS idx_models_printer_id ON models(printer_id) WHERE printer_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_pack_tags_tag_id ON pack_tags(tag_id);
-- Schema 30. Every foreign-key child column leads an index, the rule
-- test_every_foreign_key_child_column_leads_an_index holds for every
-- table: pack_tag_hidden's primary key covers user_id, and these two
-- cover the rest of its keys. The `created_by` indexes are NOT here but
-- in initialize_schema, for the reason idx_packs_category is: this
-- script runs first and in full, and on an existing `tags`/`pack_tags`
-- the CREATE TABLE above is a no-op, so an index over a column the
-- rebuild has not added yet fails with "no such column".
CREATE INDEX IF NOT EXISTS idx_pack_tag_hidden_pack_id ON pack_tag_hidden(pack_id);
CREATE INDEX IF NOT EXISTS idx_pack_tag_hidden_tag_id ON pack_tag_hidden(tag_id);
CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_pack_tags_pack_id ON pack_tags(pack_id);
CREATE INDEX IF NOT EXISTS idx_packs_source_hash ON packs(source_hash);

-- Schema version 21. SQLite does not index a foreign-key column on its
-- own, and these three are the only questions anything asks of a print
-- job: what did this job print, was this model ever printed, was
-- anything in this pack ever printed.
--
-- The last two are PARTIAL on the same argument as
-- idx_models_printed_status below: a linked row is the minority - 31%
-- of real object names match nothing in the library and never will -
-- so a full index would be every object row to find the linked ones.
-- `name` is deliberately NOT indexed: the linking pass reads every row
-- anyway because it is a full pass, and no user query starts from one.
CREATE INDEX IF NOT EXISTS idx_print_job_objects_job
    ON print_job_objects(print_job_id);
CREATE INDEX IF NOT EXISTS idx_print_job_objects_model
    ON print_job_objects(model_id) WHERE model_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_print_job_objects_pack
    ON print_job_objects(pack_id) WHERE pack_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_print_jobs_printer
    ON print_jobs(printer_id) WHERE printer_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_pack_covers_sha1 ON pack_covers(source_sha1);

-- Schema version 24. One row per time a printer RAN a job, as its own
-- Moonraker history records it - see architecture.md,
-- "Print runs". A separate table from print_jobs because print_jobs is one
-- row per FILE and one real file has 55 runs.
--
-- THE KEY IS THREE COLUMNS, NOT TWO. Both real printers number their
-- jobs from 000000, so a job id means nothing without its printer. And
-- the id is a counter Moonraker owns: if a history reset restarts it, a
-- (printer_id, moonraker_job_id) upsert would silently overwrite years
-- of runs with new ones. The same job fetched again has the same start,
-- so a print that was running at the last import still updates in place.
--
-- `status` HAS NO CHECK. One printer's 473 runs yield five values and
-- another's 665 a sixth, `in_progress` - stale rows Moonraker never
-- finalised. A CHECK written from one machine rejects the other.
--
-- `ended_at` is nullable because three of the 1,138 real runs have no
-- end: they died within 0.25 s of starting.
--
-- `printer_id` is RESTRICT, not CASCADE: deleting a printer must not
-- delete the evidence of what it printed. remove_printer leaves a
-- printer that has runs as it is, and this makes the database refuse even
-- if some future caller forgets to ask it.
--
-- `link_state` and `confirmed_at` are print_job_objects' two axes, for
-- the same reasons: the outcome, and whether a person decided it.
--
-- `printed_on_id` and `printed_on` (schema 90) are of a run an admin assigned
-- to another printer: the id and the name of the one that printed it, both
-- NULL for a run still with its own. The id has no foreign key on purpose. It
-- outlives the printer, whose id is never given to another, and it is what
-- keeps a second copy out when that printer's history is read again; a rename
-- takes the name along.
CREATE TABLE IF NOT EXISTS print_runs (
    id INTEGER PRIMARY KEY,
    printer_id INTEGER NOT NULL REFERENCES printers(id) ON DELETE RESTRICT,
    moonraker_job_id TEXT NOT NULL,
    print_job_id INTEGER REFERENCES print_jobs(id) ON DELETE SET NULL,
    remote_path TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    print_seconds REAL,
    filament_mm REAL,
    link_state TEXT NOT NULL CHECK (link_state IN ('unique', 'ambiguous', 'unmatched')),
    confirmed_at TEXT,
    metadata_json TEXT,
    printed_on_id INTEGER,
    printed_on TEXT,
    UNIQUE (printer_id, moonraker_job_id, started_at)
);

-- print_job_objects_unlinked, applied to a run: a print_jobs row that
-- goes away (the archive scan drops a file it no longer finds) must not
-- leave a run saying `unique` about nothing. Both narrowings carry over
-- unchanged, for the reasons written beside that trigger. Dropped and
-- recreated rather than IF NOT EXISTS, which is the lesson that comment
-- records: IF NOT EXISTS keeps the first body forever.
DROP TRIGGER IF EXISTS print_runs_unlinked;
CREATE TRIGGER print_runs_unlinked
AFTER UPDATE OF print_job_id ON print_runs
WHEN old.print_job_id IS NOT NULL AND new.print_job_id IS NULL
     AND new.link_state IS old.link_state
BEGIN
    UPDATE print_runs
    SET link_state = 'unmatched', confirmed_at = NULL
    WHERE id = new.id;
END;

CREATE INDEX IF NOT EXISTS idx_print_runs_job
    ON print_runs(print_job_id) WHERE print_job_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_print_runs_printer ON print_runs(printer_id);

-- Schema version 20. The two scans that survived the facet work:
-- `status:` and `type:` are EXISTS-over-models on columns with no
-- index, and cost 164 ms and 60 ms on the reference library.
--
-- PARTIAL, because the interesting rows are the rare ones - only 8,131
-- of 729,062 models declare a print technology and none at all are
-- printed, so a full index would be 729,062 entries to find 8,131.
-- COVERING (`pack_id` as the second column) because the query only ever
-- wants which packs qualify: with it, `p.id IN (SELECT pack_id FROM
-- models WHERE ...)` is answered out of the index and the models table
-- is never touched.
CREATE INDEX IF NOT EXISTS idx_models_printed_status
    ON models(printed_status, pack_id) WHERE printed_status <> 'none';
CREATE INDEX IF NOT EXISTS idx_models_print_technology
    ON models(print_technology, pack_id) WHERE print_technology IS NOT NULL;

-- Schema version 20. Substring search over model paths. `relative_path
-- LIKE '%term%'` cannot use an index, so every keystroke scanned all
-- 729,062 paths - 164 ms for the list and another 81 ms for the facets
-- above it, on a 300 ms debounce.
--
-- TRIGRAM, not the default tokenizer, and that is the whole reason this
-- is usable here: trigram answers `LIKE '%x%'` semantics exactly -
-- substring, unanchored, case-folded - so it narrows without changing
-- what matches. A word tokenizer would quietly stop matching
-- `Dragon_Egg_v2.stl` for "egg".
--
-- EXTERNAL CONTENT (`content='models'`), so the paths are stored once,
-- in `models`, and this holds only the index. `columnsize=0` drops the
-- per-row length table FTS5 keeps for bm25 ranking - 8.4 MB of it here,
-- for a ranking nothing asks for: this table is only ever asked which
-- rowids match.
--
-- It has to live HERE, in the same file as `models`, however much it
-- would prefer to sit beside the regenerable thumbnails: SQLite resolves
-- an external-content table's content in the FTS table's own database,
-- and a trigger body may not name a qualified table at all. Both were
-- tried. backup_to empties it in the copy instead, which reaches the
-- same place - see there.
CREATE VIRTUAL TABLE IF NOT EXISTS models_fts USING fts5(
    relative_path,
    content='models',
    content_rowid='id',
    tokenize='trigram',
    columnsize=0
);

-- The index is only correct if nothing can write a path without it
-- noticing, which rules out doing this at the call sites: `models` is
-- written by accept, by reconcile's adopt and re-sync, by merge, and -
-- with no code path at all - by packs' ON DELETE CASCADE.
--
-- A MISSING row is the only real failure. A stale one is harmless,
-- because every query post-filters the narrowed set with the same LIKE
-- it always used, so an extra candidate is simply dropped. That
-- asymmetry is why the update trigger fires on the path column
-- specifically: `printed_status`, `print_technology` and `printer_id`
-- are updated one row at a time from the WebUI and have nothing to do
-- with this index, and a bare AFTER UPDATE would rewrite an index entry
-- on every "mark printed" click.
CREATE TRIGGER IF NOT EXISTS models_fts_ai AFTER INSERT ON models BEGIN
    INSERT INTO models_fts(rowid, relative_path) VALUES (new.id, new.relative_path);
END;
CREATE TRIGGER IF NOT EXISTS models_fts_ad AFTER DELETE ON models BEGIN
    INSERT INTO models_fts(models_fts, rowid, relative_path) VALUES ('delete', old.id, old.relative_path);
END;
CREATE TRIGGER IF NOT EXISTS models_fts_au AFTER UPDATE OF relative_path ON models BEGIN
    INSERT INTO models_fts(models_fts, rowid, relative_path) VALUES ('delete', old.id, old.relative_path);
    INSERT INTO models_fts(rowid, relative_path) VALUES (new.id, new.relative_path);
END;
"""

#: The second database file, ATTACHed as `images` by connect(). It holds
#: nothing but rendered bytes.
#:
#: WHY A SECOND FILE. At the reference library's 635,230 renderable
#: models the thumbnails alone are ~5.7 GB as WebP, and the covers
#: another ~150 MB, against a few hundred MB for everything else. Keeping
#: them in `omnichest3d.db` makes every `db backup` copy them, every
#: `VACUUM INTO` read them, and the retention policy the automatic-backup
#: entry asks for five times more expensive - for content that is
#: **regenerable**. The split is what lets a backup policy treat the two
#: differently, and it is why backup_to deliberately copies `main` alone.
#:
#: WHAT IT COSTS. `ON DELETE CASCADE` does not cross an ATTACH, so every
#: place that removes a model, a pack or a cover row deletes the matching
#: bytes itself - see _forget_model_images and _forget_pack_images, which
#: exist so those sites share one answer rather than four. The tables
#: below therefore carry no foreign key at all: one that could not be
#: enforced would be a comment pretending to be a constraint.
_IMAGES_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS images.thumbnails (
    model_id INTEGER PRIMARY KEY,
    thumbnail_data BLOB NOT NULL,
    generated_at TEXT NOT NULL,
    -- 1 for a thumbnail shrunk from the model's large picture rather
    -- than drawn (execution/picture_thumbnails.py): opaque, on the
    -- light theme's grey, so it can be told apart and drawn again
    -- later.
    from_picture INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS images.pack_cover_images (
    pack_id INTEGER PRIMARY KEY,
    thumbnail_data BLOB NOT NULL,
    -- When the bytes were made: the moment their pack_covers row's
    -- generated_at holds, written with it. The two differ when the
    -- library was restored without these pictures, and the bytes are
    -- then another cover's (_reconcile_image_store). Added to a store
    -- made before it on open, with its index.
    generated_at TEXT
);

-- Schema version 21. The plate render a slicer wrote into a .gcode,
-- re-encoded. Here rather than beside the job row for the reason this
-- whole file exists: it is regenerable - a re-scan reads it back out of
-- the gcode - so a backup should not carry it.
--
-- Keyed by print_job_id, which is a different id space from the
-- model_id above; sharing `images.thumbnails` between the two would
-- have them silently overwrite each other.
CREATE TABLE IF NOT EXISTS images.print_job_previews (
    print_job_id INTEGER PRIMARY KEY,
    thumbnail_data BLOB NOT NULL,
    -- The moment its print_jobs row's `picture_at` holds, written with
    -- it, as a cover's is.
    generated_at TEXT NOT NULL
);

-- When each was made, without the bytes stored before it: what every open
-- compares with the jobs' `picture_at` (_reconcile_image_store).
CREATE INDEX IF NOT EXISTS images.idx_print_previews_made ON print_job_previews(print_job_id, generated_at);

-- "Does this model have a thumbnail, and from when" without touching a
-- page that holds thumbnail bytes. A rowid probe into `thumbnails` lands
-- on a leaf it shares with BLOBs, so a query that asks the question of
-- many models reads a fair part of a multi-gigabyte file; this index is
-- 27 MB at the target library and answers it alone. SQLite still prefers
-- the rowid probe, so the queries that ask it of many models name it with
-- INDEXED BY (list_models_missing_thumbnails and its two siblings) -
-- which is why it lives here, not in _SCHEMA_SQL: this script runs on
-- every start, so wherever the table is, the index is too, and a
-- thumbnails.db deleted and rebuilt gets both back.
CREATE INDEX IF NOT EXISTS images.idx_thumbnails_present ON thumbnails(model_id, generated_at);

-- The other half of main.meta's pairing.
CREATE TABLE IF NOT EXISTS images.meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

#: How many rows the one-off move below carries per transaction. Small
#: enough that an interrupt costs seconds of work, large enough that the
#: 10,842 rows on the production database are 22 commits rather than
#: 10,842.
_IMAGE_MOVE_CHUNK = 500



def _ensure_column(conn: sqlite3.Connection, table: str, column: str, coltype: str) -> None:
    """ALTER TABLE ADD COLUMN, unlike CREATE TABLE/INDEX IF NOT EXISTS, isn't
    idempotent on its own - re-running the whole schema script (e.g. because
    a real deployed db is stuck below _SCHEMA_VERSION for some other reason)
    would crash on a column added by an earlier run. Guard it explicitly so
    the full script stays safe to replay, matching every other statement
    in it."""
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {coltype}")


def _ensure_users_display_name_case_insensitive(conn: sqlite3.Connection) -> None:
    """Schema version 5: login usernames must ignore case ("Admin" and
    "admin" are the same account). SQLite can't ALTER a column's
    collation in place, so this rebuilds the table - safe here since
    `id` is preserved (INTEGER PRIMARY KEY = rowid, copied explicitly),
    so sessions.user_id/user_marks.user_id foreign keys stay valid
    without needing to touch either of those tables, and SQLite doesn't
    check foreign key integrity on DROP/RENAME (only on DML against the
    child table, neither of which happens here). Guarded by checking
    sqlite_master's own SQL text for the already-migrated collation, so
    replaying this against an already-migrated db - or a fresh
    CREATE TABLE that already has it - is a no-op, matching this
    module's "whole script safe to replay" invariant.

    The DROP TABLE IF EXISTS below is the other half of that invariant,
    and the one that was missing: a rebuild interrupted between its
    CREATE and its DROP leaves `users_recreate` behind while the guard
    above still reads false, and every later start would re-run the
    CREATE and fail with "already exists". The half-built copy holds
    nothing the original does not."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'").fetchone()
    if row is None or "COLLATE NOCASE" in row[0]:
        return
    conn.execute("DROP TABLE IF EXISTS users_recreate")
    conn.execute(
        """
        CREATE TABLE users_recreate (
            id INTEGER PRIMARY KEY,
            display_name TEXT NOT NULL UNIQUE COLLATE NOCASE,
            role TEXT NOT NULL DEFAULT 'viewer' CHECK (role IN ('admin', 'viewer')),
            created_at TEXT NOT NULL,
            password_hash TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO users_recreate (id, display_name, role, created_at, password_hash) "
        "SELECT id, display_name, role, created_at, password_hash FROM users"
    )
    conn.execute("DROP TABLE users")
    conn.execute("ALTER TABLE users_recreate RENAME TO users")


def _ensure_thumbnails_use_blob_storage(conn: sqlite3.Connection) -> None:
    """Schema version 8: small thumbnails move from one file per model
    under <config_path>/thumbnails/ to a BLOB column - at real target
    scale (~700K models), that's 700K extra small files on top of the
    full-size previews already living in the library, a real
    filesystem-hygiene concern (backup/sync crawling a huge flat
    directory, per-file block-size rounding waste) for content that's
    never used by anything except the WebUI. SQLite can't ALTER a
    column's type in place, so this rebuilds the table (same pattern as
    _ensure_users_display_name_case_insensitive) - reading each existing
    row's file bytes off disk during the copy so real, already-generated
    thumbnails survive the migration rather than silently disappearing. A
    row whose file is already missing is skipped (logged, not fatal) -
    it'll simply get re-rendered next time something touches that model.
    Guarded by checking sqlite_master's own SQL text, so replaying this
    against an already-migrated db - or a fresh CREATE TABLE that already
    has the blob column - is a no-op, and a `thumbnails_recreate` left by
    an interrupted rebuild is dropped rather than collided with."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='thumbnails'").fetchone()
    if row is None or "thumbnail_data" in row[0]:
        return
    conn.execute("DROP TABLE IF EXISTS thumbnails_recreate")
    conn.execute(
        """
        CREATE TABLE thumbnails_recreate (
            id INTEGER PRIMARY KEY,
            model_id INTEGER NOT NULL UNIQUE REFERENCES models(id) ON DELETE CASCADE,
            thumbnail_data BLOB NOT NULL,
            generated_at TEXT NOT NULL
        )
        """
    )
    for old in conn.execute("SELECT id, model_id, thumbnail_path, generated_at FROM thumbnails").fetchall():
        try:
            data = Path(old["thumbnail_path"]).read_bytes()
        except OSError:
            logger.warning(
                "thumbnail file missing during blob-storage migration, dropping row for model %s (%s)",
                old["model_id"],
                old["thumbnail_path"],
            )
            continue
        conn.execute(
            "INSERT INTO thumbnails_recreate (id, model_id, thumbnail_data, generated_at) VALUES (?, ?, ?, ?)",
            (old["id"], old["model_id"], data, old["generated_at"]),
        )
    conn.execute("DROP TABLE thumbnails")
    conn.execute("ALTER TABLE thumbnails_recreate RENAME TO thumbnails")


def _ensure_thumbnail_cache_removed(conn: sqlite3.Connection) -> None:
    """Schema version 9: the disposable pre-accept thumbnail_cache table
    (added in schema version 8 for a "Generate Thumbnails" step that ran
    between Run and Accept) was removed - thumbnail generation is now a
    fully independent, library-wide background operation
    (execution/thumbnailing.py's generate_missing_thumbnails) that never
    needs to run before accept at all, so there's nothing left to cache
    ahead of time. DROP TABLE IF EXISTS is trivially idempotent on its
    own - no sqlite_master guard needed."""
    conn.execute("DROP TABLE IF EXISTS thumbnail_cache")


def _ensure_pack_covers_allow_every_rule(conn: sqlite3.Connection) -> None:
    """Schema version 14: the `source` CHECK gains 'first_image' and
    'deep_image' (execution/covers.py rules 3 and 4). SQLite cannot
    ALTER a constraint in place, so this rebuilds the table - the same
    pattern, and the same sqlite_master guard, as
    _ensure_users_display_name_case_insensitive above.

    The copy carries `thumbnail_data` rather than letting detection
    re-derive the table, and that matters twice. An 'admin' cover is the
    only thing in this database that no rule can reproduce - it is a
    person's decision - and the blobs are ~12 kB of already-rendered
    work each, which at the target library's scale is a backfill pass
    nobody asked for.

    `pack_id` is the INTEGER PRIMARY KEY and is copied explicitly, so
    the ON DELETE CASCADE from `packs` still resolves; nothing
    references pack_covers, so no other table is affected.

    A `pack_covers_recreate` left behind by an interrupted rebuild is
    dropped first - it holds nothing the original does not, and leaving
    it there made every later start fail.
    """
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='pack_covers'").fetchone()
    if row is None or "first_image" in row[0]:
        return
    conn.execute("DROP TABLE IF EXISTS pack_covers_recreate")
    conn.execute(
        """
        CREATE TABLE pack_covers_recreate (
            pack_id INTEGER PRIMARY KEY REFERENCES packs(id) ON DELETE CASCADE,
            relative_path TEXT NOT NULL,
            source TEXT NOT NULL CHECK (source IN ('named', 'only_image', 'first_image', 'deep_image', 'admin')),
            source_sha1 TEXT NOT NULL,
            thumbnail_data BLOB,
            generated_at TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO pack_covers_recreate "
        "(pack_id, relative_path, source, source_sha1, thumbnail_data, generated_at) "
        "SELECT pack_id, relative_path, source, source_sha1, thumbnail_data, generated_at FROM pack_covers"
    )
    conn.execute("DROP TABLE pack_covers")
    conn.execute("ALTER TABLE pack_covers_recreate RENAME TO pack_covers")
    # The index went with the old table. _SCHEMA_SQL creates it
    # IF NOT EXISTS, but that script has already run by the time this
    # does, so recreating it here is what keeps the sweep's lookup
    # indexed on a migrated database.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pack_covers_sha1 ON pack_covers(source_sha1)")


def _ensure_pack_covers_allow_a_video(conn: sqlite3.Connection) -> None:
    """Schema version 18: `video_path` is added and the `source` CHECK
    gains 'video' (execution/covers.py's video rule).

    Two changes, one rebuild. The column alone would be an
    _ensure_column, but SQLite cannot ALTER a constraint in place, so
    the CHECK forces the table-rebuild pattern anyway - the same one,
    and the same sqlite_master guard, as
    _ensure_pack_covers_allow_every_rule above.

    Every existing row keeps a NULL `video_path`, which is exactly
    right: nothing in a library predating this had a video cover, and
    the measurement says nothing in one will gain one by accident -
    across one library, 20 videos sit at a pack root and NOT ONE of them
    is named after its pack.

    Drops a leftover `pack_covers_recreate` first, for the reason given
    in _ensure_pack_covers_allow_every_rule.
    """
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='pack_covers'").fetchone()
    if row is None or "video_path" in row[0]:
        return
    conn.execute("DROP TABLE IF EXISTS pack_covers_recreate")
    conn.execute(
        """
        CREATE TABLE pack_covers_recreate (
            pack_id INTEGER PRIMARY KEY REFERENCES packs(id) ON DELETE CASCADE,
            relative_path TEXT NOT NULL,
            source TEXT NOT NULL CHECK (
                source IN ('named', 'only_image', 'first_image', 'deep_image', 'video', 'admin')
            ),
            source_sha1 TEXT NOT NULL,
            thumbnail_data BLOB,
            generated_at TEXT,
            video_path TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO pack_covers_recreate "
        "(pack_id, relative_path, source, source_sha1, thumbnail_data, generated_at) "
        "SELECT pack_id, relative_path, source, source_sha1, thumbnail_data, generated_at FROM pack_covers"
    )
    conn.execute("DROP TABLE pack_covers")
    conn.execute("ALTER TABLE pack_covers_recreate RENAME TO pack_covers")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pack_covers_sha1 ON pack_covers(source_sha1)")


def _ensure_imports_can_be_paused(conn: sqlite3.Connection) -> None:
    """Schema 39: library_imports.status gains 'paused' and loses
    'stopped'.

    A CHECK cannot be altered, so the table is rebuilt in place, keeping
    every row and its id - the pattern _ensure_tag_names_are_case_
    insensitive uses, guarded the same way on the stored CREATE. A
    'stopped' row becomes 'paused', which is what it meant: an admin
    stopped it, or a restart did, and either way it waits for the button.
    Not 'running', which would now mean "resume me at startup" - a
    restart is not the moment to start an import nobody asked for.

    Drops a leftover `library_imports_recreate` first: an interrupted
    rebuild would otherwise fail every later start.
    """
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='library_imports'").fetchone()
    if row is None or "'paused'" in row[0]:
        return
    conn.execute("DROP TABLE IF EXISTS library_imports_recreate")
    conn.execute(
        """
        CREATE TABLE library_imports_recreate (
            id INTEGER PRIMARY KEY,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            status TEXT NOT NULL CHECK (status IN ('running', 'paused', 'finished', 'failed')),
            stopped_reason TEXT,
            index_finished_at TEXT,
            stages TEXT NOT NULL,
            started_by INTEGER REFERENCES users(id) ON DELETE SET NULL
        )
        """
    )
    conn.execute(
        """
        INSERT INTO library_imports_recreate
            (id, started_at, finished_at, status, stopped_reason, index_finished_at, stages, started_by)
        SELECT id, started_at, finished_at,
               CASE status WHEN 'stopped' THEN 'paused' ELSE status END,
               stopped_reason, index_finished_at, stages, started_by
        FROM library_imports
        """
    )
    conn.execute("DROP TABLE library_imports")
    conn.execute("ALTER TABLE library_imports_recreate RENAME TO library_imports")
    # The index went with the old table; _SCHEMA_SQL ran before this.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_library_imports_started_by "
        "ON library_imports(started_by) WHERE started_by IS NOT NULL"
    )


#: Every column of library_folders, in the order _SCHEMA_SQL makes them.
_LIBRARY_FOLDER_COLUMNS = (
    "id, path, label, origin, read_only, unavailable_since, set_aside_at, added_at, added_by, "
    "thumbnails_held_at, thumbnails_held_by, thumbnails_started_at, forgotten_at, forgotten_by, "
    "name_rules, junk_rules, modelless_packs, share_address"
)


#: Every column of client_computers, in the order _SCHEMA_SQL makes them.
_CLIENT_COMPUTER_COLUMNS = (
    "id, user_id, name, key_hash, created_at, paired_at, last_seen_at, last_seen_ip, revoked_at, "
    "helper_version, helper_platform, helper_built_at"
)


#: The words a model with no embedded preview was recorded in before
#: schema 86: "no preview image in the file, and a .lys cannot be read any
#: other way", or for a .duf "beside the file named after it".
_OLD_NO_PREVIEW_DETAIL = re.compile(
    r"^no preview image (?:in the file|beside the file named after it), "
    r"and a (?P<ext>\.\S+) cannot be read any other way$"
)


def _reword_no_preview_failures(conn: sqlite3.Connection) -> int:
    """Schema 86: each failure recorded in the old words for a model with
    no embedded preview takes the words a backfill records now
    (`embedded_preview.no_preview_detail`). How many."""
    from omnichest3d.rendering.embedded_preview import no_preview_detail

    reworded = 0
    old = conn.execute(
        "SELECT DISTINCT detail FROM thumbnail_failures "
        "WHERE reason = 'no_preview' AND detail LIKE 'no preview image %'"
    ).fetchall()
    for (detail,) in old:
        match = _OLD_NO_PREVIEW_DETAIL.match(detail)
        if match is not None:
            reworded += conn.execute(
                "UPDATE thumbnail_failures SET detail = ? WHERE reason = 'no_preview' AND detail = ?",
                (no_preview_detail(match["ext"]), detail),
            ).rowcount
    return reworded


def _ensure_printers_have_a_place_and_two_states(conn: sqlite3.Connection) -> None:
    """Schema 88: a printer's location is its `area`, beside a `rack` that
    starts as 1, it has a brand, a model and a purpose, and it is in use or
    retired: `disabled` and `hidden` both become `retired`.

    Rebuilt in place as _ensure_computer_ids_are_never_reused rebuilds
    `client_computers`, and for its reasons: the ids are copied, and
    foreign keys are off for the ladder, so the DROP takes the printer off
    no model and no print. Keyed on the `rack` column. A database from
    before schema 24 has no `status`, and every printer in it is in use."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(printers)")}
    if not columns or "rack" in columns:
        return
    conn.execute("DROP TABLE IF EXISTS printers_recreate")
    conn.execute(
        """
        CREATE TABLE printers_recreate (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            printer_type TEXT NOT NULL,
            brand TEXT,
            model TEXT,
            purpose TEXT,
            area TEXT,
            rack TEXT NOT NULL DEFAULT '1',
            volume_x_mm REAL,
            volume_y_mm REAL,
            volume_z_mm REAL,
            created_at TEXT NOT NULL,
            moonraker_url TEXT,
            moonraker_key TEXT,
            last_seen_at TEXT,
            monitoring_enabled INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'in_use' CHECK (status IN ('in_use', 'retired'))
        )
        """
    )
    kept = (
        "id, name, printer_type, volume_x_mm, volume_y_mm, volume_z_mm, created_at, "
        "moonraker_url, moonraker_key, last_seen_at, monitoring_enabled"
    )
    status = "CASE status WHEN 'active' THEN 'in_use' ELSE 'retired' END" if "status" in columns else "'in_use'"
    conn.execute(
        f"INSERT INTO printers_recreate ({kept}, area, status) "
        f"SELECT {kept}, NULLIF(TRIM(location), ''), {status} FROM printers"
    )
    conn.execute("DROP TABLE printers")
    conn.execute("ALTER TABLE printers_recreate RENAME TO printers")


def _ensure_computer_ids_are_never_reused(conn: sqlite3.Connection) -> None:
    """Schema 85: `client_computers.id` becomes AUTOINCREMENT, so a
    computer paired after the highest-numbered one was revoked takes a new
    id rather than the revoked one's. This browser's choice on My
    computers (session_prefs.OPEN_TARGET) and the relay's link to a helper
    name a computer by its id, in memory, and a revoke does not reach
    them: the next computer paired took the choice, and Open… started a
    slicer on a computer nobody chose.

    Rebuilt in place as _ensure_library_ids_are_never_reused rebuilds
    `library_folders`, and for its reasons: the ids are copied, foreign
    keys are off for the ladder, so the DROP takes no pairing waiting to
    overwrite a computer (computer_pairings cascades), and SQLite sets the
    table's sequence to the highest id copied. Keyed on the table's own
    SQL; a leftover `client_computers_recreate` is dropped first. The
    table's indexes are its two UNIQUE constraints, made again by the
    CREATE."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='client_computers'").fetchone()
    if row is None or "AUTOINCREMENT" in row[0].upper():
        return
    conn.execute("DROP TABLE IF EXISTS client_computers_recreate")
    conn.execute(
        """
        CREATE TABLE client_computers_recreate (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            name TEXT NOT NULL COLLATE NOCASE,
            key_hash TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL,
            paired_at TEXT NOT NULL,
            last_seen_at TEXT,
            last_seen_ip TEXT,
            revoked_at TEXT,
            helper_version TEXT,
            helper_platform TEXT,
            helper_built_at TEXT,
            UNIQUE (user_id, name)
        )
        """
    )
    conn.execute(
        f"INSERT INTO client_computers_recreate ({_CLIENT_COMPUTER_COLUMNS}) "
        f"SELECT {_CLIENT_COMPUTER_COLUMNS} FROM client_computers"
    )
    conn.execute("DROP TABLE client_computers")
    conn.execute("ALTER TABLE client_computers_recreate RENAME TO client_computers")


def _ensure_sessions_keep_only_a_hash(conn: sqlite3.Connection) -> None:
    """Schema 83: `sessions. token`, the browser's cookie as issued,
    becomes `token_hash`, its SHA-256 (users.session_key), so the
    database holds no cookie that signs anyone in. Each row is hashed in
    place, so nobody is signed out. Keyed on the column's name, which is
    what tells a row hashed from one not, so the ladder replayed hashes
    nothing twice.

    `secure_delete` for the rows rewritten, whatever the build of SQLite
    has by default: the cookies are still good, and the pages their old
    rows leave free go out with an Export."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
    if "token" not in columns:
        return
    secure = conn.execute("PRAGMA main.secure_delete").fetchone()[0]
    conn.execute("PRAGMA main.secure_delete = ON")
    try:
        conn.execute("ALTER TABLE sessions RENAME COLUMN token TO token_hash")
        tokens = [row[0] for row in conn.execute("SELECT token_hash FROM sessions")]
        conn.executemany(
            "UPDATE sessions SET token_hash = ? WHERE token_hash = ?",
            [(session_key(token), token) for token in tokens],
        )
    finally:
        conn.execute(f"PRAGMA main.secure_delete = {int(secure)}")


def _ensure_library_ids_are_never_reused(conn: sqlite3.Connection) -> None:
    """Schema 82: `library_folders.id` becomes AUTOINCREMENT, so a
    library added after the highest-numbered one was removed takes a new
    id rather than the removed one's - and with it the pre-check's and
    the pack sets' Library choices that named it.

    Rebuilt in place, as _ensure_users_display_name_case_insensitive
    rebuilds `users` and for its reasons: the ids are copied, so every
    pack's, import's, Clean-up record's and duplicate choice's folder_id
    stays valid, and foreign keys are off for the ladder, so the DROP
    takes none of their rows with it (library_cleanup and
    duplicate_choices cascade). SQLite sets the table's sequence to the
    highest id copied. Keyed on the table's own SQL; a leftover
    `library_folders_recreate` is dropped first. The table's three
    indexes go with it and are made again here."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='library_folders'").fetchone()
    if row is None or "AUTOINCREMENT" in row[0].upper():
        return
    conn.execute("DROP TABLE IF EXISTS library_folders_recreate")
    conn.execute(
        """
        CREATE TABLE library_folders_recreate (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            path TEXT NOT NULL UNIQUE,
            label TEXT NOT NULL,
            origin TEXT NOT NULL CHECK (origin IN ('environment', 'page')),
            read_only INTEGER NOT NULL DEFAULT 0,
            unavailable_since TEXT,
            set_aside_at TEXT,
            added_at TEXT NOT NULL,
            added_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            thumbnails_held_at TEXT,
            thumbnails_held_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            thumbnails_started_at TEXT,
            forgotten_at TEXT,
            forgotten_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            name_rules TEXT,
            junk_rules TEXT,
            modelless_packs TEXT CHECK (modelless_packs IN ('delete', 'review', 'keep')),
            share_address TEXT
        )
        """
    )
    conn.execute(
        f"INSERT INTO library_folders_recreate ({_LIBRARY_FOLDER_COLUMNS}) "
        f"SELECT {_LIBRARY_FOLDER_COLUMNS} FROM library_folders"
    )
    conn.execute("DROP TABLE library_folders")
    conn.execute("ALTER TABLE library_folders_recreate RENAME TO library_folders")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_library_folders_added_by "
        "ON library_folders(added_by) WHERE added_by IS NOT NULL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_library_folders_thumbnails_held_by "
        "ON library_folders(thumbnails_held_by) WHERE thumbnails_held_by IS NOT NULL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_library_folders_forgotten_by "
        "ON library_folders(forgotten_by) WHERE forgotten_by IS NOT NULL"
    )


def _ensure_imports_can_be_reviewed(conn: sqlite3.Connection) -> None:
    """Schema 44: library_imports.status gains 'review', and the table
    gains `review_wanted`, `reviewed_at` and `reviewed_by`.

    Rebuilt in place for the CHECK, as _ensure_imports_can_be_paused did
    for 'paused', guarded the same way on the stored CREATE, every row and
    id kept. Every import there is wanted no review: each was made before
    there was one. Runs after schema 40's folder_id, which it carries."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='library_imports'").fetchone()
    if row is None or "'review'" in row[0]:
        return
    conn.execute("DROP TABLE IF EXISTS library_imports_recreate")
    conn.execute(
        """
        CREATE TABLE library_imports_recreate (
            id INTEGER PRIMARY KEY,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            status TEXT NOT NULL CHECK (status IN ('running', 'paused', 'review', 'finished', 'failed')),
            stopped_reason TEXT,
            index_finished_at TEXT,
            stages TEXT NOT NULL,
            started_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            folder_id INTEGER REFERENCES library_folders(id),
            review_wanted INTEGER NOT NULL DEFAULT 0,
            reviewed_at TEXT,
            reviewed_by INTEGER REFERENCES users(id) ON DELETE SET NULL
        )
        """
    )
    conn.execute(
        """
        INSERT INTO library_imports_recreate
            (id, started_at, finished_at, status, stopped_reason, index_finished_at, stages, started_by, folder_id)
        SELECT id, started_at, finished_at, status, stopped_reason, index_finished_at, stages, started_by, folder_id
        FROM library_imports
        """
    )
    conn.execute("DROP TABLE library_imports")
    conn.execute("ALTER TABLE library_imports_recreate RENAME TO library_imports")
    # The indexes went with the old table; the ladder makes them again
    # just below.


def _ensure_tag_names_are_case_insensitive(conn: sqlite3.Connection) -> None:
    """Schema version 30: `tags.name` gains COLLATE NOCASE, and the
    table gains `created_by`/`created_at`.

    One rebuild for both, because SQLite cannot ALTER a collation in
    place - the same pattern, and the same sqlite_master guard, as
    _ensure_users_display_name_case_insensitive, which did this for
    login names. `id` is copied explicitly (INTEGER PRIMARY KEY =
    rowid), so every pack_tags.tag_id keeps pointing at the tag it
    pointed at.

    **Done before the first row exists, which is the whole reason it is
    cheap.** Both tables are empty: nothing has ever written a tag. Once
    people have typed some, `Star Wars` and `star wars` would already be
    two rows and this migration would have to merge them and decide
    which name won.

    Drops a leftover `tags_recreate` first, because a rebuild
    interrupted between its CREATE and its DROP leaves the copy behind
    while the guard still reads false: every later start would fail with
    "already exists".
    """
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='tags'").fetchone()
    if row is None or "COLLATE NOCASE" in row[0]:
        return
    conn.execute("DROP TABLE IF EXISTS tags_recreate")
    conn.execute(
        """
        CREATE TABLE tags_recreate (
            id INTEGER PRIMARY KEY,
            kind TEXT NOT NULL CHECK (kind IN ('category', 'tag')),
            name TEXT NOT NULL COLLATE NOCASE,
            created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at TEXT,
            UNIQUE(kind, name)
        )
        """
    )
    # INSERT OR IGNORE, not a plain INSERT: on a database that somehow
    # did acquire tags, two rows differing only in case now collide on
    # the case-insensitive UNIQUE, and losing the second is better than
    # refusing to start. Nothing reaches this branch today - both tables
    # are empty everywhere - and the log line says so if one ever does.
    before = conn.execute("SELECT COUNT(*) FROM tags").fetchone()[0]
    conn.execute("INSERT OR IGNORE INTO tags_recreate (id, kind, name) SELECT id, kind, name FROM tags")
    after = conn.execute("SELECT COUNT(*) FROM tags_recreate").fetchone()[0]
    if before != after:
        logger.warning(
            "schema 30: %d tag name(s) differed only in case and were folded into one", before - after
        )
    conn.execute("DROP TABLE tags")
    conn.execute("ALTER TABLE tags_recreate RENAME TO tags")
    # The indexes went with the old table. _SCHEMA_SQL creates them
    # IF NOT EXISTS and has already run by the time this does, so they
    # are recreated here - the same footnote _ensure_pack_covers_*
    # carries.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tags_created_by ON tags(created_by) WHERE created_by IS NOT NULL")


def _ensure_tested_slicers_per_platform(conn: sqlite3.Connection) -> None:
    """Schema version 76: a slicer's Tested tick is one per platform. The key
    gains the platform, which SQLite cannot add to a key in place, so the table
    is built again with the ticks it holds, each a Windows one - every helper
    that has reported a slicer so far is a Windows one. Schema version 80: a
    Mac is a platform too, which the platform's CHECK must allow, and SQLite
    cannot change a CHECK in place either, so a table that has platforms but
    not the Mac's is built again the same way, each tick keeping its platform.
    Drops a leftover `tested_slicers_recreate` first."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='tested_slicers'").fetchone()
    if row is None or "'darwin'" in row[0]:
        return
    platform = "platform" if "platform" in row[0] else "'windows'"
    conn.execute("DROP TABLE IF EXISTS tested_slicers_recreate")
    conn.execute(
        """
        CREATE TABLE tested_slicers_recreate (
            slicer_id TEXT NOT NULL,
            platform TEXT NOT NULL DEFAULT 'windows' CHECK (platform IN ('windows', 'linux', 'darwin')),
            marked_at TEXT NOT NULL,
            marked_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            PRIMARY KEY (slicer_id, platform)
        )
        """
    )
    conn.execute(
        "INSERT INTO tested_slicers_recreate (slicer_id, platform, marked_at, marked_by) "
        f"SELECT slicer_id, {platform}, marked_at, marked_by FROM tested_slicers"
    )
    conn.execute("DROP TABLE tested_slicers")
    conn.execute("ALTER TABLE tested_slicers_recreate RENAME TO tested_slicers")
    # The index went with the old table (see _ensure_tag_names_are_case_insensitive).
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_tested_slicers_marked_by "
        "ON tested_slicers(marked_by) WHERE marked_by IS NOT NULL"
    )


def _ensure_packs_have_a_category(conn: sqlite3.Connection) -> None:
    """Schema version 16: backfill `packs.category` from the folder each
    pack already sits in.

    Derived in Python rather than SQL because the derivation has to be
    the same one every insert uses - paths.category_of_pack_path - and a
    second copy expressed as string surgery over stl_out_path is exactly
    the drifting-writers problem the column exists to avoid.

    Only touches rows where it is NULL, so replaying the schema script
    against an already-migrated database is a no-op, and so a future
    feature that legitimately clears a category is not undone by the
    next startup. Cheap enough to do inline: a row for each pack, one
    UPDATE each by primary key.
    """
    rows = conn.execute("SELECT id, stl_out_path FROM packs WHERE category IS NULL").fetchall()
    updates = [(category_of_pack_path(path), pack_id) for pack_id, path in rows if category_of_pack_path(path)]
    if not updates:
        return
    conn.executemany("UPDATE packs SET category = ? WHERE id = ?", updates)
    logger.info("schema 16: filled in the category of %d pack(s) from their folder", len(updates))


def _move_thumbnails_into_the_images_database(conn: sqlite3.Connection) -> int:
    """The rendered bytes move to `thumbnails.db`, and the model
    thumbnails are re-encoded from PNG to WebP on the way.

    **Resumable by construction, and cheap once done.** The presence of
    `main.thumbnails` IS the "not yet moved" marker, and rows already in
    `images.thumbnails` are skipped - so an interrupt costs at most one
    chunk, and a finished installation pays one `sqlite_master` lookup
    at startup because the table is gone. That is why this runs outside
    initialize_schema's single transaction: chunked commits and
    all-or-nothing are the same thing inside one.

    Re-encoding needs no re-render - decode PNG, encode WebP, ~10 ms
    each, minutes for a whole table - which is the entire reason the item
    ranked as urgent as it did. Doing it after a large library is
    ingested would be a pass over 635,230 rows instead of 10,842.

    A row whose bytes cannot be decoded at all is moved as it is rather
    than dropped: it is still whatever the routes have been serving, the
    media type is sniffed from the bytes rather than assumed
    (rendering/encode.py), and losing a thumbnail to a conversion is a
    worse outcome than storing one that never shrank.
    """
    table = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='thumbnails'"
    ).fetchone()
    if table is None:
        return 0
    moved = 0
    while True:
        rows = conn.execute(
            """
            SELECT t.model_id, t.thumbnail_data, t.generated_at
            FROM thumbnails t
            WHERE t.model_id NOT IN (SELECT model_id FROM images.thumbnails)
            LIMIT ?
            """,
            (_IMAGE_MOVE_CHUNK,),
        ).fetchall()
        if not rows:
            break
        with conn:
            conn.executemany(
                "INSERT OR REPLACE INTO images.thumbnails (model_id, thumbnail_data, generated_at) "
                "VALUES (?, ?, ?)",
                [(row[0], _as_webp(row[1]), row[2]) for row in rows],
            )
        moved += len(rows)
    with conn:
        conn.execute("DROP TABLE thumbnails")
    logger.info("schema 19: moved %d thumbnail(s) into thumbnails.db as WebP", moved)
    return moved


def _as_webp(data: bytes) -> bytes:
    """Re-encoded, or the original bytes if they are already WebP or
    cannot be read at all."""
    if data[:4] == b"RIFF":
        return data
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            return encode.thumbnail_bytes(image)
    except Exception as e:  # noqa: BLE001 - one unreadable row must not stop the move
        logger.warning("could not re-encode a stored thumbnail (%s); moved as it was", e)
        return data


def _move_cover_images_into_the_images_database(conn: sqlite3.Connection) -> int:
    """The same move for `pack_covers.thumbnail_data`, and no re-encoding
    at all: a cover is already a JPEG (execution/covers.py measured it at
    5.5x smaller than PNG for a photograph) and stays one. Only where it
    is stored changes.

    The column is dropped once the bytes are out, which is what makes
    this resumable in the same way the one above is: a `pack_covers` that
    still has the column is one that has not finished.
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(pack_covers)")}
    if "thumbnail_data" not in columns:
        return 0
    moved = 0
    while True:
        rows = conn.execute(
            """
            SELECT pack_id, thumbnail_data, generated_at FROM pack_covers
            WHERE thumbnail_data IS NOT NULL
              AND pack_id NOT IN (SELECT pack_id FROM images.pack_cover_images)
            LIMIT ?
            """,
            (_IMAGE_MOVE_CHUNK,),
        ).fetchall()
        if not rows:
            break
        with conn:
            conn.executemany(
                "INSERT OR REPLACE INTO images.pack_cover_images (pack_id, thumbnail_data, generated_at) "
                "VALUES (?, ?, ?)",
                [(row[0], row[1], row[2]) for row in rows],
            )
        moved += len(rows)
    with conn:
        conn.execute("ALTER TABLE pack_covers DROP COLUMN thumbnail_data")
    logger.info("schema 19: moved %d cover image(s) into thumbnails.db", moved)
    return moved


def _ensure_search_index_is_built(conn: sqlite3.Connection) -> bool:
    """Fills `models_fts` when it is empty and `models` is not, and says
    whether it did.

    Three situations reach this, and it cannot tell them apart - which is
    the point of asking the question this way rather than keying off the
    schema version:

    * the migration that first creates the table;
    * a database restored from a backup, which deliberately arrives with
      the index emptied (see backup_to);
    * an index somebody dropped, or one that never finished building.

    All three want the same thing, and an empty library wants nothing:
    `EXISTS` rather than a count, so the common case - every startup
    after the first - is one index probe and not a scan of the index.

    Rebuilt with FTS5's own `rebuild`, which reads the content table
    directly; measured at **22 s for 729,062 paths** on the reference
    library, once. It runs in one transaction, so a process killed
    part-way through leaves an empty index rather than half of one, and
    the next startup asks this same question and gets the same answer.

    **"Is it empty" has to be asked with a MATCH.** Every obvious probe
    lies: `COUNT(*)` on an external-content table counts the CONTENT
    table, so it returns 729,062 for an index holding nothing, and both
    shadow tables (`models_fts_data`, `models_fts_idx`) read identically
    before a build and after one - measured, all four states. The only
    thing that tells them apart is asking the index for something it must
    contain, so this takes one real path and looks for three characters
    of it.
    """
    probe = conn.execute(
        "SELECT relative_path FROM models WHERE LENGTH(relative_path) >= ? LIMIT 1",
        (_FTS_MIN_FRAGMENT,),
    ).fetchone()
    if probe is None:
        # An empty library, or one whose every path is shorter than a
        # trigram. Nothing to index either way.
        return False
    trigram = probe[0][:_FTS_MIN_FRAGMENT].replace('"', '""')
    indexed = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM models_fts WHERE models_fts MATCH ?)", (f'"{trigram}"',)
    ).fetchone()[0]
    if indexed:
        return False
    conn.execute("INSERT INTO models_fts(models_fts) VALUES ('rebuild')")
    return True


def _reconcile_image_store(conn: sqlite3.Connection) -> None:
    """Make `thumbnails.db` agree with `omnichest3d.db`, on every
    initialize_schema.

    The two files are joined by `models.id`, `pack_covers.pack_id` and
    `print_jobs.id` and by nothing else, and the two things an operator
    is told they may do each broke that silently and for good:

    - **Restoring a `db backup`** beside the newer `thumbnails.db`. Ids
      are reused (no AUTOINCREMENT, and even that would not help:
      `sqlite_sequence` is restored with the backup), so the models
      filed since the backup left thumbnails behind, reconcile re-adopted
      other folders under the same ids, and those showed another model's
      picture - which the backfill never replaced, since a row existed.
    - **Deleting `thumbnails.db`** to reclaim space. Thumbnails came back
      with a backfill, but every cover stayed broken: "is there a cover"
      is `pack_covers.generated_at`, in the file that survived, so the
      cover backfill saw nothing to do and the card linked a 404.

    What is done, each step in its own transaction and logged when it
    did anything:

    (a)-(c) thumbnails, cover images and print previews whose owner row
    is gone are deleted - orphans of a restore, or of a power cut
    between the two files' commits (WAL does not make one commit atomic
    across an ATTACH).

    (d) a cover marked rendered with no bytes behind it is marked
    unrendered, so the cover backfill makes it again. So is one whose
    bytes were made at another moment than its row says
    (`pack_cover_images.generated_at`): a library restored without its
    pictures names the cover of its day, while the bytes beside it are of
    a cover chosen or drawn since, or of another pack that had its id.
    Those bytes go first, and (d) does the rest.

    A print's picture is paired by its own time too
    (`print_jobs.picture_at`). One made at another moment goes, and the
    next reading of the print files finds it missing
    (print_job_is_current) and reads that file again.

    (e) the pairing: an id freed AND reused between a backup and its
    restore is not an orphan, so (a) cannot see it. Each file's `meta`
    holds a `store_id`, equal while they belong together. backup_to gives
    its copy a fresh one plus `backup_taken_at`, so a restored file
    differs from the thumbnails beside it, and on this open every
    thumbnail generated after the backup is dropped - one made before it
    provably still shows the model the backup has under that id. With no
    `backup_taken_at` to go by (a database restored from before this
    existed, or files shuffled by hand), nothing can be vouched for and
    every thumbnail is dropped: re-rendering is slow, but a wrong picture
    is permanent. Either way both files then get a fresh `store_id` in
    common, so restoring the same backup again is caught again. A pair
    with no `store_id` yet (the first open after the upgrade) or a
    `thumbnails.db` created a moment ago simply gets one - there is
    nothing in the second to doubt.

    **Pictures restored with a library of their own** say when: a pair's
    first open writes `restored_at` in the pictures' `meta`, and so does
    database_restore.apply_pending for any pair it puts in place
    (mark_pictures_restored). A copy of the library taken before that
    moment was the library of the pictures the restore replaced, and
    these vouch for none of it: every thumbnail is dropped. Restoring
    *Before a restore* after a pair kept them all, as older than the
    copy, and showed under a reused id the picture of the model the pair
    had there.

    (f) a plain copy: `cp` of this file, restored beside the thumbnails
    it was copied from, carries their `store_id`, so (e) sees a matched
    pair. Every thumbnail write also moves `thumbnails_through` in this
    file's `meta` (library_db.images), so a thumbnail newer than that was
    written after the copy, and is dropped. A file with no stamp yet is
    given the newest thumbnail's time, as (e) gives a first `store_id`.
    """
    orphans = {
        "thumbnail(s)": "DELETE FROM images.thumbnails INDEXED BY idx_thumbnails_present "
        "WHERE model_id NOT IN (SELECT id FROM models)",
        "cover image(s)": "DELETE FROM images.pack_cover_images WHERE pack_id NOT IN (SELECT pack_id FROM pack_covers)",
        "print preview(s)": "DELETE FROM images.print_job_previews "
        "WHERE print_job_id NOT IN (SELECT id FROM print_jobs)",
    }
    for what, delete in orphans.items():
        # Asked first, so the ordinary open - nothing wrong - takes no
        # write lock on either file.
        if not conn.execute(delete.replace("DELETE FROM", "SELECT 1 FROM", 1) + " LIMIT 1").fetchone():
            continue
        with conn:
            removed = conn.execute(delete).rowcount
        logger.info("removed %d %s whose owner is no longer in the library database", removed, what)

    _cover_images_say_when(conn)
    if conn.execute(f"{_COVER_BYTES_OF_ANOTHER_MOMENT} LIMIT 1").fetchone():
        with conn:
            removed = conn.execute(
                f"DELETE FROM images.pack_cover_images WHERE pack_id IN ({_COVER_BYTES_OF_ANOTHER_MOMENT})"
            ).rowcount
        logger.warning(
            "%d cover image(s) were made at another moment than their pack's cover says, so they show "
            "another cover; the cover backfill makes them again",
            removed,
        )

    if conn.execute(f"{_PRINT_PICTURES_OF_ANOTHER_MOMENT} LIMIT 1").fetchone():
        with conn:
            removed = conn.execute(
                f"DELETE FROM images.print_job_previews WHERE print_job_id IN ({_PRINT_PICTURES_OF_ANOTHER_MOMENT})"
            ).rowcount
        logger.warning(
            "%d print picture(s) were made at another moment than their print says, so they may show another "
            "print; the next reading of the print files makes them again",
            removed,
        )

    unbacked = (
        "pack_covers WHERE generated_at IS NOT NULL "
        "AND pack_id NOT IN (SELECT pack_id FROM images.pack_cover_images)"
    )
    if conn.execute(f"SELECT 1 FROM {unbacked} LIMIT 1").fetchone():
        with conn:
            reset = conn.execute(f"UPDATE {unbacked.replace('WHERE', 'SET generated_at = NULL WHERE', 1)}").rowcount
        logger.info("%d cover(s) had no rendered image behind them; the cover backfill will make them again", reset)

    main_id = _meta(conn, "main", "store_id")
    images_id = _meta(conn, "images", "store_id")
    taken = _meta(conn, "main", "backup_taken_at")
    if main_id is not None and main_id == images_id and taken is None:
        _drop_thumbnails_a_copy_never_knew(conn)
        return
    with conn:
        if images_id is not None and main_id != images_id:
            restored = _meta(conn, "images", "restored_at")
            if taken is not None and restored is not None and taken < restored:
                dropped = conn.execute("DELETE FROM images.thumbnails").rowcount
                why = (
                    f"because this database was copied at {taken}, before the pictures beside it were "
                    f"restored with another ({restored})"
                )
            elif taken is not None:
                dropped = conn.execute(
                    "DELETE FROM images.thumbnails WHERE generated_at > ?", (taken,)
                ).rowcount
                why = f"generated after the backup this database was restored from ({taken})"
            else:
                dropped = conn.execute("DELETE FROM images.thumbnails").rowcount
                why = "and nothing says which of them predate this database"
            if dropped:
                logger.warning(
                    "the thumbnail store is not the one this database was last used with: "
                    "dropped %d thumbnail(s) %s; the backfill renders them again",
                    dropped,
                    why,
                )
        elif images_id is not None and taken is not None:
            # A pair, put in place by a restore or by hand.
            conn.execute("INSERT OR REPLACE INTO images.meta (key, value) VALUES ('restored_at', ?)", (_now_iso(),))
        fresh = secrets.token_hex(16)
        conn.execute("INSERT OR REPLACE INTO main.meta (key, value) VALUES ('store_id', ?)", (fresh,))
        conn.execute("DELETE FROM main.meta WHERE key = 'backup_taken_at'")
        conn.execute("INSERT OR REPLACE INTO images.meta (key, value) VALUES ('store_id', ?)", (fresh,))


#: Step (d)'s question: the covers whose bytes were made at another
#: moment than their row says. Through the index, which holds both
#: columns: read through the table, every open would take each cover's
#: bytes off the disk to reach the time stored after them.
_COVER_BYTES_OF_ANOTHER_MOMENT = (
    "SELECT i.pack_id FROM images.pack_cover_images i INDEXED BY idx_cover_images_made "
    "LEFT JOIN pack_covers c ON c.pack_id = i.pack_id WHERE i.generated_at IS NOT c.generated_at"
)


#: The same question of the prints' pictures, through their own index. A
#: job whose `picture_at` is NULL says nothing about its picture, and its
#: file is read again by the next scan whatever is there.
_PRINT_PICTURES_OF_ANOTHER_MOMENT = (
    "SELECT i.print_job_id FROM images.print_job_previews i INDEXED BY idx_print_previews_made "
    "JOIN print_jobs j ON j.id = i.print_job_id WHERE j.picture_at IS NOT NULL AND j.picture_at != i.generated_at"
)


def mark_pictures_restored(conn: sqlite3.Connection) -> None:
    """The pictures were just put in place with a library of their own,
    by a restore of a pair (database_restore.apply_pending). Their
    `restored_at` is now, so a copy of the library taken before it is
    not judged against them by its time; and the two files get a fresh
    `store_id` in common, so a plain copy made before it, an Export,
    which carried the id they shared, no longer pairs with them. A
    stamped pair's first open has done both already
    (_reconcile_image_store); an Export's pair has no stamp to tell it
    by."""
    fresh = secrets.token_hex(16)
    with conn:
        conn.execute("INSERT OR REPLACE INTO images.meta (key, value) VALUES ('restored_at', ?)", (_now_iso(),))
        conn.execute("INSERT OR REPLACE INTO main.meta (key, value) VALUES ('store_id', ?)", (fresh,))
        conn.execute("INSERT OR REPLACE INTO images.meta (key, value) VALUES ('store_id', ?)", (fresh,))


def _cover_images_say_when(conn: sqlite3.Connection) -> None:
    """Step (d)'s column: `pack_cover_images.generated_at`, added to a
    store made before it, as every column of the attached file is, and
    its index. Filled from the covers' rows when the two files are a
    pair, as they are on the open that upgrades; when they are not,
    nothing vouches for the bytes, and step (d) has every cover made
    again. The index is the one read step (d) makes on every open: at
    8,424 covers, 95 MB of bytes."""
    if "generated_at" not in {row[1] for row in conn.execute("PRAGMA images.table_info(pack_cover_images)")}:
        main_id = _meta(conn, "main", "store_id")
        images_id = _meta(conn, "images", "store_id")
        with conn:
            conn.execute("ALTER TABLE images.pack_cover_images ADD COLUMN generated_at TEXT")
            if images_id is None or images_id == main_id:
                filled = conn.execute(
                    "UPDATE images.pack_cover_images SET generated_at = "
                    "(SELECT c.generated_at FROM pack_covers c WHERE c.pack_id = pack_cover_images.pack_id)"
                ).rowcount
                logger.info("gave %d cover image(s) the time their cover was made", filled)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS images.idx_cover_images_made ON pack_cover_images(pack_id, generated_at)"
    )


def _print_pictures_say_when(conn: sqlite3.Connection) -> int:
    """Give each print the time its picture was made (schema 103), in the
    migration's transaction, and return how many. Only while the two
    files are a pair: beside another library's pictures nothing vouches
    for them, and every print file is read again."""
    images_id = _meta(conn, "images", "store_id")
    if images_id is not None and images_id != _meta(conn, "main", "store_id"):
        return 0
    return conn.execute(
        "UPDATE print_jobs SET picture_at = "
        "(SELECT i.generated_at FROM images.print_job_previews i WHERE i.print_job_id = print_jobs.id) "
        "WHERE id IN (SELECT print_job_id FROM images.print_job_previews)"
    ).rowcount


def _drop_thumbnails_a_copy_never_knew(conn: sqlite3.Connection) -> None:
    """Step (f) of _reconcile_image_store: the thumbnails written after
    the newest one this file has seen, which only a restored copy of it
    can be missing. One read when nothing is wrong (31 ms over 750,000
    thumbnails, measured), so the ordinary open takes no write lock."""
    through = _meta(conn, "main", "thumbnails_through")
    if through is None:
        newest = conn.execute("SELECT MAX(generated_at) FROM images.thumbnails").fetchone()[0]
        if newest is not None:
            with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO main.meta (key, value) VALUES ('thumbnails_through', ?)", (newest,)
                )
        return
    if not conn.execute("SELECT 1 FROM images.thumbnails WHERE generated_at > ? LIMIT 1", (through,)).fetchone():
        return
    with conn:
        dropped = conn.execute("DELETE FROM images.thumbnails WHERE generated_at > ?", (through,)).rowcount
    logger.warning(
        "the library database is older than the thumbnails beside it, so it was restored from a backup: "
        "dropped %d thumbnail(s) generated after %s, the newest it knew of; the backfill renders them again",
        dropped,
        through,
    )


#: Which database a copy is of, in `meta`: given once, as the database is
#: first opened, and carried into every copy, which copies `meta` whole.
#: `store_id` cannot say it: every copy is given one of its own
#: (backup_to), and a restore brings the copy's in. A restore keeps this
#: one (database_restore.stage), so a copy of another server's database
#: put back starts a count of its own and never prunes that server's
#: copies.
DATABASE_ID = "database_id"


def _ensure_database_id(conn: sqlite3.Connection) -> None:
    """The database's own id, given the first time it is opened, once:
    read first, so an open that finds it takes no write lock."""
    if _meta(conn, "main", DATABASE_ID) is not None:
        return
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO main.meta (key, value) VALUES (?, ?)", (DATABASE_ID, secrets.token_hex(16))
        )


def _meta(conn: sqlite3.Connection, schema: str, key: str) -> str | None:
    row = conn.execute(f"SELECT value FROM {schema}.meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


#: The model kinds every database counted before schema 54 kept them.
_MODEL_KINDS_BEFORE_54 = frozenset(
    {"stl", "3mf", "step", "stp", "obj", "lys", "chitubox", "scad", "blend", "fbx", "ztl", "zpr", "max", "3ds",
     "c4d", "skp"}
)

#: A resin slicer's project of a kind schema 54's sync made models of
#: without marking their packs resin: `.lyt`, `.form`, `.fw3d`.
_RESIN_KINDS_SINCE_54 = frozenset(RESIN_PROJECT_EXTS) - _MODEL_KINDS_BEFORE_54


def _mark_resin(conn: sqlite3.Connection, kinds: frozenset[str] | set[str]) -> int:
    """A pack holding a model of one of `kinds` - resin slicers' projects -
    marked resin, as a reading marks one when it adopts the pack
    (library_db.detect_resin_signal_from_names): where no technology is
    set, for one that is set stays ("always overridable, and never
    re-clobbered", architecture.md). How many packs were marked."""
    if not kinds:
        return 0
    ordered = sorted(kinds)
    return conn.execute(
        "UPDATE packs SET print_technology = 'resin' WHERE print_technology IS NULL "
        f"AND id IN (SELECT pack_id FROM models WHERE ext IN ({', '.join('?' * len(ordered))}))",
        ordered,
    ).rowcount


#: A cut-short verdict that counted its records against its header's
#: count (rendering/integrity._binary_verdict), and what it counted.
_COUNTED_SHORT = re.compile(r"holds ([\d,]+) of the ([\d,]+) triangles? its header counts")


def _let_go_of_verdicts_the_rules_changed(conn: sqlite3.Connection) -> int:
    """Schema 79: lets go of each verdict that two changed rules could
    change, and of the model's pictures (library_db.redraw_model), in
    the migration's transaction. The first rule changes every verdict
    told by a far-out coordinate: each *damaged* and *holds no model*
    verdict on a model judged by its triangles, every format but
    Blender, judged by its blocks. The second changes a *cut short*
    verdict whose header counted at most COUNT_SLACK more triangles than
    the file held; whether it ends on a whole record and none is
    scrambled is for the judge, which reads the file. How many models
    were let go."""
    from omnichest3d.library_db.packs import redraw_model
    from omnichest3d.rendering.integrity import COUNT_SLACK

    asked = []
    for model_id, kind, detail, ext in conn.execute(
        "SELECT c.model_id, c.kind, c.detail, m.ext FROM model_checks c JOIN models m ON m.id = c.model_id "
        "WHERE c.kind IN ('damaged', 'no_model', 'cut_short')"
    ):
        if kind == "cut_short":
            counted = _COUNTED_SHORT.match(detail)
            if counted is None:
                continue
            held, count = (int(group.replace(",", "")) for group in counted.groups())
            if count - held > COUNT_SLACK:
                continue
        elif ext == "blend":
            continue
        asked.append(model_id)
    for model_id in asked:
        conn.execute("DELETE FROM model_checks WHERE model_id = ?", (model_id,))
        redraw_model(conn, model_id)
    return len(asked)


def _let_go_of_colours_read_as_filament_18(conn: sqlite3.Connection) -> int:
    """Schema 101: lets go of each reading of colours that names filament
    18, in the migration's transaction: an old version read a filament
    painted above 18 as 18. How many models were let go."""
    asked = [row[0] for row in conn.execute("SELECT DISTINCT model_id FROM model_colours WHERE slot = 18")]
    for model_id in asked:
        conn.execute("DELETE FROM model_colours WHERE model_id = ?", (model_id,))
        conn.execute("DELETE FROM model_colour_readings WHERE model_id = ?", (model_id,))
    return len(asked)


def _sliced_plates_are_no_models(conn: sqlite3.Connection) -> int:
    """Schema 107: forgets the models row of each sliced plate in the container
    of a 3MF, with its pictures and marks: such a file holds G-code and no model
    (constants.SLICED_3MF_ENDING). The file stays, and so does its row in the
    content index, which the Sliced files tab lists. The next reading of each
    pack would drop the rows too. How many there were."""
    from omnichest3d.library_db.images import _forget_model_images

    plates = [
        row[0]
        for row in conn.execute("SELECT id FROM models WHERE relative_path LIKE ?", (f"%{SLICED_3MF_ENDING}",))
    ]
    with conn:
        _forget_model_images(conn, plates)
        conn.executemany("DELETE FROM models WHERE id = ?", [(model_id,) for model_id in plates])
    return len(plates)


def _sync_model_kinds(conn: sqlite3.Connection) -> None:
    """Give every file of a model kind the code counts and this database
    did not - constants.MODEL_EXTS against `model_kinds` - its models
    row, from the content index: the row a reading of its pack would add
    (execution/reconcile.py's re-sync, library_db.add_model), by the
    same test as execution/pack_scan.py's, without walking a share. A
    pack not indexed yet gets its rows from its next reading, as before;
    a pack marked gone, when it is found again. A kind the code no
    longer counts is only forgotten here: its rows go at each pack's
    next reading, as a file that stopped being a model does. A resin
    slicer's project among the kinds added makes its pack resin, as a
    reading would (_mark_resin).

    One query when nothing changed, which is every start but the first
    after a kind is added. That one reads every index row once."""
    known = {row[0] for row in conn.execute("SELECT ext FROM model_kinds")}
    if known == MODEL_EXTS:
        return
    added = MODEL_EXTS - known
    rows = []
    if added:
        for pack_id, relative_path, size_bytes in conn.execute(
            "SELECT f.pack_id, f.relative_path, f.size_bytes FROM pack_files f "
            "JOIN packs p ON p.id = f.pack_id WHERE p.missing_since IS NULL"
        ):
            name = relative_path.rsplit("/", 1)[-1]
            ext = content_kinds.counted_ext(name)
            if ext in added and not is_macos_metadata_path(relative_path):
                rows.append((pack_id, relative_path, ext, size_bytes))
    with conn:
        # The cursor's count, not the connection's: the search index's
        # trigger writes a row for each of these too.
        made = conn.executemany(
            "INSERT OR IGNORE INTO models (pack_id, relative_path, ext, size_bytes) VALUES (?, ?, ?, ?)", rows
        ).rowcount
        resin = _mark_resin(conn, added & RESIN_PROJECT_EXTS)
        conn.executemany("INSERT OR IGNORE INTO model_kinds (ext) VALUES (?)", [(ext,) for ext in sorted(added)])
        conn.executemany("DELETE FROM model_kinds WHERE ext = ?", [(ext,) for ext in sorted(known - MODEL_EXTS)])
    if added:
        logger.info(
            "Counted %d more kinds of model (%s): %d files the index had read are models now%s",
            len(added),
            ", ".join(f".{ext}" for ext in sorted(added)),
            made,
            f", and {resin} pack{'' if resin == 1 else 's'} holding a resin slicer's project resin" if resin else "",
        )


def _build_search_index_if_missing(conn: sqlite3.Connection) -> None:
    """_ensure_search_index_is_built, plus the commit and the line in the
    log that a 22-second startup owes the person watching it."""
    started = time.monotonic()
    if _ensure_search_index_is_built(conn):
        conn.commit()
        logger.info(
            "built the model-path search index for %d model(s) in %.1fs",
            conn.execute("SELECT COUNT(*) FROM models").fetchone()[0],
            time.monotonic() - started,
        )


def initialize_schema(conn: sqlite3.Connection) -> None:
    current_version = conn.execute("PRAGMA user_version").fetchone()[0]
    # The attached store is created on every connection, not only when
    # the main schema is behind: a `thumbnails.db` deleted to reclaim
    # space is a supported thing to do to a regenerable file, and the
    # backfill that refills it must not need a schema bump to run.
    conn.executescript(_IMAGES_SCHEMA_SQL)
    # Added to a store made before it, on every open as the store itself
    # is: the attached file has no schema version of its own.
    if "from_picture" not in {row[1] for row in conn.execute("PRAGMA images.table_info(thumbnails)")}:
        conn.execute("ALTER TABLE images.thumbnails ADD COLUMN from_picture INTEGER NOT NULL DEFAULT 0")
    if current_version >= _SCHEMA_VERSION:
        # Before anything else touches either file - and so before
        # anything can reuse an id - see _reconcile_image_store.
        _reconcile_image_store(conn)
        _ensure_database_id(conn)
        # Not a migration, but the search index still has to be asked
        # about - for the same reason the attached store above is created
        # unconditionally. A database restored from a backup arrives at
        # the current version with its index deliberately emptied
        # (backup_to), and an index that only ever gets built by a
        # version bump would leave that database silently finding
        # nothing. See _ensure_search_index_is_built for the other two
        # ways this happens.
        _build_search_index_if_missing(conn)
        _sync_model_kinds(conn)
        return
    # Said before and after: the server answers nobody until this is done,
    # and a log that stands still reads as a tool that hangs. A new
    # database is not one being updated.
    updating = current_version > 0
    if updating:
        logger.info("Updating the database for this version. This can take a few minutes with a large library.")
    # foreign_keys can't be toggled inside a transaction (SQLite no-ops
    # the PRAGMA there), so this must happen outside the `with conn:`
    # below. Needed for _ensure_users_display_name_case_insensitive:
    # confirmed for real that SQLite applies sessions/user_marks'
    # ON DELETE CASCADE the moment their referenced `users` table is
    # DROPPED (not just on row-level DELETE), which would silently wipe
    # every session and mark rather than just rebuilding users. connect()
    # always turns foreign_keys back ON for the connection's normal
    # lifetime (e.g. delete_pack's cascade relies on it), so it's
    # restored immediately after, still outside any transaction.
    conn.execute("PRAGMA foreign_keys = OFF")
    with conn:
        conn.executescript(_SCHEMA_SQL)
        # `with conn:` alone does NOT make this block a transaction, and
        # the comment that once said "single transaction" was wrong for
        # a decade of statements. Python's legacy transaction mode opens
        # one for DML only, never for DDL, and executescript commits
        # before it runs - so every CREATE, ALTER and DROP below ran in
        # autocommit, each committed on its own. A process killed
        # between a rebuild's CREATE TABLE and its DROP left
        # `<table>_recreate` committed, the guard still false, and every
        # later start failing with "table <table>_recreate already
        # exists". BEGIN IMMEDIATE makes the block what it always
        # claimed to be: `with conn:` commits it on the way out and
        # rolls it back on an exception, so the ladder is all-or-nothing
        # and the version bump lands with the shape it describes. (The
        # rebuild helpers also DROP a leftover `_recreate` table of
        # their own, which is what repairs a database already stuck this
        # way.)
        conn.execute("BEGIN IMMEDIATE")
        _ensure_column(conn, "library_schedules", "watched", "INTEGER NOT NULL DEFAULT 1 CHECK (watched IN (0, 1))")
        _ensure_column(conn, "users", "password_hash", "TEXT")
        _ensure_column(conn, "packs", "source_hash", "TEXT")
        _ensure_column(conn, "packs", "dest_manifest_hash", "TEXT")
        _ensure_column(conn, "source_hash_cache", "exact_extracted_bytes", "INTEGER")
        _ensure_users_display_name_case_insensitive(conn)
        _ensure_thumbnails_use_blob_storage(conn)
        _ensure_thumbnail_cache_removed(conn)
        _ensure_pack_covers_allow_every_rule(conn)
        _ensure_column(conn, "packs", "category", "TEXT")
        # After the column exists, not with the other CREATE INDEXes in
        # _SCHEMA_SQL: that script runs FIRST and in full, and on an
        # already-created `packs` table CREATE TABLE IF NOT EXISTS is a
        # no-op - so an index over a column ALTER TABLE has not added yet
        # fails with "no such column". Caught rehearsing the migration
        # against a copy of the live database, which is the only place
        # it shows: a fresh database has the column from the CREATE.
        conn.execute("CREATE INDEX IF NOT EXISTS idx_packs_category ON packs(category)")
        _ensure_packs_have_a_category(conn)
        _ensure_column(conn, "packs", "hidden", "INTEGER NOT NULL DEFAULT 0")
        _ensure_pack_covers_allow_a_video(conn)
        _ensure_column(conn, "print_job_objects", "confirmed_at", "TEXT")
        _ensure_confirmed_links_use_their_own_column(conn)
        _ensure_column(
            conn,
            "print_jobs",
            "technology",
            "TEXT NOT NULL DEFAULT 'fdm' CHECK (technology IN ('resin', 'fdm'))",
        )
        _ensure_material_columns_are_not_called_filament(conn)
        _ensure_column(conn, "printers", "moonraker_url", "TEXT")
        _ensure_column(conn, "printers", "moonraker_key", "TEXT")
        _ensure_column(conn, "printers", "last_seen_at", "TEXT")
        _ensure_column(conn, "printers", "monitoring_enabled", "INTEGER NOT NULL DEFAULT 1")
        _ensure_printers_have_a_place_and_two_states(conn)
        # Schema 25: the per-model orientation correction. NULL is identity,
        # so the ALTER adds it to every existing row as "no correction".
        _ensure_column(conn, "models", "orientation", "TEXT")
        # Schema 30: tags become writable. The rebuild carries `tags`
        # over; `pack_tags` only gains columns, so it is two
        # _ensure_columns - and `pack_tag_hidden` needs no step at all,
        # being a new table _SCHEMA_SQL creates.
        _ensure_tag_names_are_case_insensitive(conn)
        _ensure_column(conn, "pack_tags", "created_by", "INTEGER REFERENCES users(id) ON DELETE SET NULL")
        _ensure_column(conn, "pack_tags", "created_at", "TEXT")
        # After the columns exist, never in _SCHEMA_SQL - see the note
        # beside the pack_tag_hidden indexes there. Partial, because
        # `created_by` is NULL for a deleted account and `created_by = ?`
        # implies IS NOT NULL: the shape idx_models_printer_id uses.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_pack_tags_created_by "
            "ON pack_tags(created_by) WHERE created_by IS NOT NULL"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tags_created_by "
            "ON tags(created_by) WHERE created_by IS NOT NULL"
        )
        # Schema 31: the account lifecycle. Two bare columns, no backfill
        # - every existing account is active and every existing key is
        # live, which is what both defaults say. A CHECK on a NEW column
        # is carried by ALTER TABLE ADD COLUMN, unlike a collation change
        # on an existing one, so neither needs a rebuild.
        _ensure_column(
            conn,
            "users",
            "status",
            "TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled'))",
        )
        _ensure_column(conn, "client_computers", "revoked_at", "TEXT")
        # Schema 32: the content index. The table is new and _SCHEMA_SQL
        # creates it; this is the per-pack "a pass over this pack has
        # finished", NULL for every existing pack - which is the truth,
        # since none of them has been read yet.
        _ensure_column(conn, "packs", "files_indexed_at", "TEXT")
        # Schema 36: the pack list's sort moves from memory to the session
        # row, so a restart no longer resets it. NULL - the default order
        # - for every session already open.
        _ensure_column(conn, "sessions", "sort", "TEXT")
        # Schema 37: idx_pack_files_pack_size, for a pack's size on disk.
        # Nothing to do here - it is in _SCHEMA_SQL, which the bump is what
        # makes run again. Schema 38: the account's pack-list layout. NULL
        # - the grid, as every account has had until now - needs no
        # backfill, and a CHECK on a NEW column is carried by ALTER TABLE
        # ADD COLUMN.
        _ensure_column(conn, "users", "pack_view", "TEXT CHECK (pack_view IN ('grid', 'list'))")
        # Schema 39: an import is paused, not stopped, and the long jobs that
        # resume after a restart record their state. resumable_jobs is new
        # and _SCHEMA_SQL creates it; library_imports' CHECK changes.
        _ensure_imports_can_be_paused(conn)
        # Schema 40: the libraries. library_folders is new and _SCHEMA_SQL
        # creates it. The two columns are NULL until library_folders.sync,
        # which needs the configuration this ladder does not have, gives
        # each pack its library. Each index after its column, as
        # idx_packs_category.
        _ensure_column(conn, "packs", "folder_id", "INTEGER REFERENCES library_folders(id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_packs_folder_id ON packs(folder_id)")
        _ensure_column(conn, "library_imports", "folder_id", "INTEGER REFERENCES library_folders(id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_library_imports_folder_id ON library_imports(folder_id)")
        # Schema 41: the previews a read-only library owes. 0 for every
        # existing model, which is the truth: none was rendered read-only.
        # Partial, because the backfill asks only for the few that are 1.
        _ensure_column(conn, "models", "preview_owed", "INTEGER NOT NULL DEFAULT 0")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_models_preview_owed ON models(pack_id) WHERE preview_owed = 1")
        # Schema 42: a library's thumbnails held by an admin. NULL - not
        # held - for every library there is, which is how they have all
        # behaved.
        _ensure_column(conn, "library_folders", "thumbnails_held_at", "TEXT")
        _ensure_column(
            conn, "library_folders", "thumbnails_held_by", "INTEGER REFERENCES users(id) ON DELETE SET NULL"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_library_folders_thumbnails_held_by "
            "ON library_folders(thumbnails_held_by) WHERE thumbnails_held_by IS NOT NULL"
        )
        # Schema 43: a library forgotten by an admin. NULL for every library
        # there is: none has been.
        _ensure_column(conn, "library_folders", "forgotten_at", "TEXT")
        _ensure_column(conn, "library_folders", "forgotten_by", "INTEGER REFERENCES users(id) ON DELETE SET NULL")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_library_folders_forgotten_by "
            "ON library_folders(forgotten_by) WHERE forgotten_by IS NOT NULL"
        )
        # Schema 44: a first reading waits for an admin's review. The
        # rebuild drops the table's indexes, so all four are made here. The
        # last is what visible_to_viewers_sql probes for every pack a
        # viewer is shown.
        _ensure_imports_can_be_reviewed(conn)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_library_imports_started_by "
            "ON library_imports(started_by) WHERE started_by IS NOT NULL"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_library_imports_folder_id ON library_imports(folder_id)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_library_imports_reviewed_by "
            "ON library_imports(reviewed_by) WHERE reviewed_by IS NOT NULL"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_library_imports_in_review "
            "ON library_imports(folder_id) WHERE status = 'review'"
        )
        # Schema 45: the admin's answer to the wizard's last step. NULL for
        # every import there is: none asked it.
        _ensure_column(conn, "library_imports", "thumbnails_answered_at", "TEXT")
        _ensure_column(
            conn, "library_imports", "thumbnails_answered_by", "INTEGER REFERENCES users(id) ON DELETE SET NULL"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_library_imports_thumbnails_answered_by "
            "ON library_imports(thumbnails_answered_by) WHERE thumbnails_answered_by IS NOT NULL"
        )
        # Schema 96: a library added with one press, and when it was ready.
        # 0 and NULL for every import there is: each was read by hand, and
        # hides nothing. The first index is what visible_to_viewers_sql
        # probes for every pack a viewer is shown, the second what the task
        # list asks.
        _ensure_column(conn, "library_imports", "unattended", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "library_imports", "ready_at", "TEXT")
        _ensure_column(conn, "library_imports", "ready_dismissed_at", "TEXT")
        # Schema 97: 0 for every import there is, which renamed nothing.
        # import_changes is _SCHEMA_SQL's.
        _ensure_column(conn, "library_imports", "rename_packs", "INTEGER NOT NULL DEFAULT 0")
        # Schema 98: no step for every import there is, and every change
        # listed so far a pack renamed.
        _ensure_column(conn, "library_imports", "cleanup_steps", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "import_changes", "kind", "TEXT NOT NULL DEFAULT 'pack'")
        _ensure_column(conn, "import_changes", "size_bytes", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "import_changes", "settled", "INTEGER NOT NULL DEFAULT 1")
        # Schema 99. library_line is _SCHEMA_SQL's.
        _ensure_column(conn, "library_imports", "packs_checked", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "library_imports", "stopped_at", "TEXT")
        # Schema 100: the setup wizard's step an account has reached. NULL
        # for every account there is, so a tool in use never opens the
        # wizard by itself.
        _ensure_column(conn, "users", "setup_step", "TEXT")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_library_imports_not_ready "
            "ON library_imports(folder_id) WHERE unattended = 1 AND ready_at IS NULL"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_library_imports_ready_shown "
            "ON library_imports(folder_id) WHERE ready_at IS NOT NULL AND ready_dismissed_at IS NULL"
        )
        # Schema 46: a pack a reading found gone from the share. NULL for
        # every pack there is, until the next reading looks. Partial, because
        # the gone list and the Libraries page's count ask only for the few
        # that are set.
        _ensure_column(conn, "packs", "missing_since", "TEXT")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_packs_missing ON packs(folder_id) WHERE missing_since IS NOT NULL"
        )
        # Schema 47: the wizard's Pack names step - the admin's answer to it, and
        # each library's switches.
        _ensure_column(conn, "library_imports", "names_answered_at", "TEXT")
        _ensure_column(
            conn, "library_imports", "names_answered_by", "INTEGER REFERENCES users(id) ON DELETE SET NULL"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_library_imports_names_answered_by "
            "ON library_imports(names_answered_by) WHERE names_answered_by IS NOT NULL"
        )
        _ensure_column(conn, "library_folders", "name_rules", "TEXT")
        # Schema 48: a pack's name before the tool renamed it. NULL for every
        # pack there is: none has been. Partial, because only the renamed few
        # are counted and listed.
        _ensure_column(conn, "packs", "original_name", "TEXT")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_packs_original_name ON packs(folder_id) WHERE original_name IS NOT NULL"
        )
        # Schema 49: the name a person chose for a pack's folder. NULL for
        # every pack there is: nobody has chosen one through the list yet, and
        # no rename by hand before it was recorded as one. Partial, as
        # original_name's.
        _ensure_column(conn, "packs", "chosen_name", "TEXT")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_packs_chosen_name ON packs(folder_id) WHERE chosen_name IS NOT NULL"
        )
        # Schema 50: a preview drawn from a file that has since changed.
        # 0 for every model there is: a changed file kept its old
        # thumbnail until now, and is not told apart after the fact. No
        # index: it is read with the row it is on.
        _ensure_column(conn, "models", "preview_stale", "INTEGER NOT NULL DEFAULT 0")
        # Schema 51: a pack's size on disk, kept on its row. Summed once
        # here from the index rows of every pack a pass has finished -
        # one pass over the index, where the Size sort made one per page
        # - and NULL for the rest, as pack_size_sql always said. The
        # index serves the sort in both directions, unknowns last either
        # way.
        _ensure_column(conn, "packs", "size_bytes", "INTEGER")
        if current_version < 51:
            conn.execute(f"UPDATE packs SET size_bytes = {PACK_SIZE_FROM_INDEX_SQL} WHERE files_indexed_at IS NOT NULL")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_packs_size ON packs(size_bytes DESC, id)")
        # Schema 52: each library's junk options. NULL is the defaults, for every
        # library there is.
        _ensure_column(conn, "library_folders", "junk_rules", "TEXT")
        _ensure_column(
            conn,
            "library_folders",
            "modelless_packs",
            "TEXT CHECK (modelless_packs IN ('delete', 'review', 'keep'))",
        )
        # Schema 54: the model kinds the rows were made for - the sixteen
        # every database counted before the table kept them, so the next
        # step admits the rest; or, for a database made new, today's.
        if current_version < 54:
            conn.executemany(
                "INSERT OR IGNORE INTO model_kinds (ext) VALUES (?)",
                [(ext,) for ext in sorted(_MODEL_KINDS_BEFORE_54 if current_version else MODEL_EXTS)],
            )
        # And a junk kind: an OBJ's material file no model uses, switched
        # on in every library that chose its kinds before it existed.
        if 0 < current_version < 54:
            conn.execute(
                "UPDATE library_folders SET junk_rules = json_insert(junk_rules, '$[#]', 'materials') "
                "WHERE junk_rules IS NOT NULL "
                "AND NOT EXISTS (SELECT 1 FROM json_each(junk_rules) WHERE value = 'materials')"
            )
        # Schema 55: the packs schema 54's sync gave a resin slicer's
        # project as a model without marking them resin - live, four:
        # Lychee scenes in two, PreForm jobs in two. A database older
        # than 54 has no such rows yet: the sync below makes them and
        # marks their packs itself.
        if 0 < current_version < 55:
            marked = _mark_resin(conn, _RESIN_KINDS_SINCE_54)
            if marked:
                logger.info(
                    "%d pack%s holding a resin slicer's project (%s) marked resin",
                    marked,
                    "" if marked == 1 else "s",
                    ", ".join(f".{ext}" for ext in sorted(_RESIN_KINDS_SINCE_54)),
                )
        # Schema 56: what an indexed file's bytes are when they contradict
        # its name (content_kinds.content_ext): NULL for every row there is
        # - read before the index could tell - until the look or a pass
        # reads it again, '' when they do not. Two partial indexes: the few
        # rows the extensions page lists, and the rows still to read, which
        # the look empties.
        _ensure_column(conn, "pack_files", "content_ext", "TEXT")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_pack_files_wrong_ext ON pack_files(pack_id) WHERE content_ext <> ''"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_pack_files_unread_ext ON pack_files(pack_id) WHERE content_ext IS NULL"
        )
        # Schema 57: the rule widened to every kind of file under another
        # kind's name, so an answer schema 56's narrower rule recorded - a
        # PDF named `.jpg` answered as agreeing, a `.zip` answered unread -
        # is asked again. Live had read nothing yet.
        if current_version == 56:
            conn.execute("UPDATE pack_files SET content_ext = NULL WHERE content_ext IS NOT NULL")
        # Schema 58: model_checks, the verdict on each model's file. New,
        # and _SCHEMA_SQL creates it: no row for any model there is, none
        # judged yet. Schema 59: idx_model_checks_corrupted, which
        # _SCHEMA_SQL creates over the rows there are. Schema 60: each
        # library's thumbnails start and pause on their own. When an admin
        # last started them, for the order the backfill renders them in -
        # none yet. The backfill's own pause goes: a backfill paused leaves
        # every library's thumbnails held, by the admin and at the moment
        # it was paused.
        _ensure_column(conn, "library_folders", "thumbnails_started_at", "TEXT")
        paused = conn.execute(
            "SELECT updated_at, updated_by FROM resumable_jobs WHERE name = 'thumbnails' AND state = 'paused'"
        ).fetchone()
        # Schema 61: model_checks_passed, which _SCHEMA_SQL creates - none
        # passed over yet. Schema 62: idx_pack_files_no_ext, in _SCHEMA_SQL.
        # Schema 63: the account's theme. NULL - Same as this computer - for
        # every account: none has chosen yet.
        _ensure_column(conn, "users", "theme", "TEXT")
        # Schema 64: library_cleanup, which _SCHEMA_SQL creates - no step
        # of any library has acted or been skipped through it yet.
        # Schema 65: idx_models_pack_ext_size, which _SCHEMA_SQL creates,
        # in place of the index of the pack alone.
        conn.execute("DROP INDEX IF EXISTS idx_models_pack_id")
        # Schema 66: the account's date format. NULL - as the browser
        # writes them - for every account, which is how every page wrote
        # them before.
        _ensure_column(conn, "users", "date_format", "TEXT")
        # Schema 67: a junk kind, what other programs leave - .sfk,
        # config.orynt3d - switched on in every library that chose its
        # kinds before it existed, as the material files were at 54.
        if 0 < current_version < 67:
            conn.execute(
                "UPDATE library_folders SET junk_rules = json_insert(junk_rules, '$[#]', 'program_leftovers') "
                "WHERE junk_rules IS NOT NULL "
                "AND NOT EXISTS (SELECT 1 FROM json_each(junk_rules) WHERE value = 'program_leftovers')"
            )
        # Schema 68: when a step's action last ran to its end. The runs
        # recorded before it count as finished: nothing says otherwise.
        _ensure_column(conn, "library_cleanup", "ran_at", "TEXT")
        # Schema 71: what a failure was of - the file's bytes and the
        # drawing - and how often the server stopped while drawing it. A
        # failure recorded before it has neither, so it is tried once more
        # and then stands.
        _ensure_column(conn, "thumbnail_failures", "sha256", "BLOB")
        _ensure_column(conn, "thumbnail_failures", "drawing", "INTEGER")
        _ensure_column(conn, "thumbnail_failures", "interruptions", "INTEGER NOT NULL DEFAULT 0")
        # Schema 72: a model's preview named by its whole file name. 0 for
        # every model there is: each shared preview is given to the model
        # it shows, and the others drawn again for their own, by the
        # thumbnail backfill (execution/shared_previews.py), which reads
        # the pictures.
        _ensure_column(conn, "models", "preview_by_name", "INTEGER NOT NULL DEFAULT 0")
        # Schema 74: how long each model took to draw. NULL for every model
        # there is: nothing kept it before, and the estimate says so where
        # nothing was recorded.
        _ensure_column(conn, "models", "draw_seconds", "REAL")
        # Schema 77: the helper each computer last ran. NULL for every
        # computer there is, until its next wait, a few seconds away for
        # one whose helper is running.
        for column in ("helper_version", "helper_platform", "helper_built_at"):
            _ensure_column(conn, "client_computers", column, "TEXT")
        # Schema 78: the share a library is on, as computers open it. NULL
        # for every library there is, until an admin sets it on Admin →
        # Settings.
        _ensure_column(conn, "library_folders", "share_address", "TEXT")
        # Schema 81: the account's Filaments view. NULL - the List, the
        # one view there was until now - needs no backfill, as
        # pack_view's did not.
        _ensure_column(conn, "users", "filament_view", "TEXT CHECK (filament_view IN ('list', 'colour'))")
        # Schema 89: the account's Printers page. NULL is how it opened
        # until now.
        _ensure_column(conn, "users", "printer_view", "TEXT CHECK (printer_view IN ('cards', 'list'))")
        _ensure_column(conn, "users", "printer_group", "TEXT")
        _ensure_column(conn, "users", "printer_time", "TEXT CHECK (printer_time IN ('left', 'eta'))")
        # Schema 90: the printer an assigned print was printed on. No print
        # was assigned before, so NULL is right for every row. The index is
        # what a history read again asks, and holds each print to one
        # place.
        _ensure_column(conn, "print_runs", "printed_on_id", "INTEGER")
        _ensure_column(conn, "print_runs", "printed_on", "TEXT")
        # Schema 93: a template a saved print added. No print added one
        # before.
        _ensure_column(
            conn, "colour_templates", "from_print_job_id", "INTEGER REFERENCES print_jobs(id) ON DELETE SET NULL"
        )
        _ensure_column(conn, "colour_templates", "from_print_saved", "TEXT")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_colour_templates_from_print ON colour_templates(from_print_job_id)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_print_runs_printed_on "
            "ON print_runs(printed_on_id, moonraker_job_id, started_at) WHERE printed_on_id IS NOT NULL"
        )
        # Schema 82: a library's id is never given again. After every
        # column the ladder adds to the table.
        _ensure_library_ids_are_never_reused(conn)
        # Schema 83: a session's token is kept as its hash.
        _ensure_sessions_keep_only_a_hash(conn)
        # Schema 85: a computer's id is never given again. After schema
        # 77's columns, which it carries.
        _ensure_computer_ids_are_never_reused(conn)
        # Schema 73: the slicers the helper's own list called tested, each
        # seen to open a model on a Windows PC: PrusaSlicer, Cura,
        # CHITUBOX, Lychee, OrcaSlicer and Bambu Studio. Once, on the way
        # to 73: a tick taken off afterwards stays off. Schema 76: a tick
        # per platform, the ticks so far Windows'. Schema 80: a Mac's too.
        _ensure_tested_slicers_per_platform(conn)
        if current_version < 73:
            conn.executemany(
                "INSERT OR IGNORE INTO tested_slicers (slicer_id, marked_at) VALUES (?, ?)",
                [(slicer_id, "2026-11-16T00:00:00+00:00") for slicer_id in FIRST_TESTED_SLICERS],
            )
        if 0 < current_version < 68:
            conn.execute("UPDATE library_cleanup SET ran_at = acted_at WHERE acted_at IS NOT NULL AND ran_at IS NULL")
        # Schema 69: the rule asks a file its format, not only its kind,
        # so what the index recorded under the old rule of a file whose
        # kind it now asks its format (content_kinds. FORMAT_KINDS) is
        # asked again, by the Extensions step's look. A picture's, a
        # text's and a PDF's answers stay: the rule asks them nothing
        # new.
        if 0 < current_version < 69:

            def asks_its_format(relative_path: str) -> bool:
                ext = content_kinds.ext_of(relative_path.rsplit("/", 1)[-1])
                return content_kinds.type_of_ext(ext) in content_kinds.FORMAT_KINDS

            conn.create_function("omnichest_asks_its_format", 1, asks_its_format, deterministic=True)
            asked = conn.execute(
                "UPDATE pack_files SET content_ext = NULL "
                "WHERE content_ext IS NOT NULL AND omnichest_asks_its_format(relative_path)"
            ).rowcount
            conn.create_function("omnichest_asks_its_format", 1, None)
            logger.info("schema 69: %d files are to be read again for their format", asked)
        # Schema 70: the rule tells seven more model formats by their bytes
        # (an OBJ, an FBX, a binary glTF, a PLY, a STEP, a Collada and a
        # VRML file), so every answer it gave of a file it reads as nothing
        # to say may have been one of them: each is asked again, by the
        # Extensions step's look. An answer that named an extension stays -
        # what told it is told first still - and a file whose extension the
        # rule does not know is never read.
        if 0 < current_version < 70:

            def is_read(relative_path: str) -> bool:
                return content_kinds.ext_of(relative_path.rsplit("/", 1)[-1]) in content_kinds.TYPED_EXTS

            conn.create_function("omnichest_is_read", 1, is_read, deterministic=True)
            asked = conn.execute(
                "UPDATE pack_files SET content_ext = NULL WHERE content_ext = '' AND omnichest_is_read(relative_path)"
            ).rowcount
            conn.create_function("omnichest_is_read", 1, None)
            logger.info("schema 70: %d files are to be read again for seven more model formats", asked)
        # Schema 79: two kinds of sound file are no longer marked - a
        # binary STL ending on a whole record whose header counts a few
        # more triangles than it holds, and a model drawn big. Each
        # verdict either rule could change is let go, with the model's
        # pictures, so the thumbnail backfill draws and judges it again: a
        # sound one gets its picture and its `_img_` preview back (a
        # corrupted model has neither), a broken one its mark.
        if 0 < current_version < 79:
            asked = _let_go_of_verdicts_the_rules_changed(conn)
            logger.info("schema 79: %d models are to be drawn and judged again under the new rules", asked)
        # Schema 101: every filament painted above 18 was read as 18. A
        # reading that names 18 is let go, and the next Refresh library's
        # Colors stage reads the file again.
        if 0 < current_version < 101:
            asked = _let_go_of_colours_read_as_filament_18(conn)
            logger.info("schema 101: the colors of %d models are to be read again", asked)
        # Schema 102: a filament's opacity is read. A file with colors is
        # read again by the next Refresh library, and shows the colors it has
        # until then.
        _ensure_column(conn, "model_colours", "opacity", "REAL")
        _ensure_column(conn, "colour_template_picks", "opacity", "REAL")
        _ensure_column(conn, "model_colour_readings", "read_again", "INTEGER NOT NULL DEFAULT 0")
        if 0 < current_version < 102:
            asked = conn.execute(
                "UPDATE model_colour_readings SET read_again = 1 WHERE outcome = 'colours'"
            ).rowcount
            logger.info("schema 102: the colors of %d models are to be read again, for their opacity", asked)
        # Schema 103: when each print's picture was made. The pictures there
        # are say so themselves while the two files are a pair; the print
        # files of the rest are read again by the next scan.
        _ensure_column(conn, "print_jobs", "picture_at", "TEXT")
        if 0 < current_version < 103:
            known = _print_pictures_say_when(conn)
            logger.info("schema 103: %d prints know when their picture was made", known)
        # Schema 105: a move of packs to another library whose result was
        # taken out of the panel.
        _ensure_column(conn, "pack_moves", "dismissed_at", "TEXT")
        # Schema 106: a move of whole categories, with the folders in them
        # that are no packs yet.
        _ensure_column(conn, "pack_move_packs", "to_read", "TEXT")
        # Schema 84: a merged pack's name was typed by a person, on the
        # merge form or as a pack set's name, so it is the name chosen for
        # it, and the naming rules leave it alone. A merge records it since;
        # once, on the way to 84, for the merged packs there are.
        if 0 < current_version < 84:
            kept = conn.execute(
                "UPDATE packs SET chosen_name = display_name WHERE kind = 'merged' AND chosen_name IS NULL"
            ).rowcount
            logger.info("schema 84: %d merged packs keep the name a person gave them", kept)
        # Schema 86: a model with no embedded preview is recorded as the
        # kind of file it is, "a .lys file". The failures recorded in the
        # old words take the new ones, once, so the list of models with no
        # thumbnail never shows the same kind of file in two rows.
        if 0 < current_version < 86:
            reworded = _reword_no_preview_failures(conn)
            logger.info("schema 86: %d models with no embedded preview are recorded in the new words", reworded)
        if current_version < 60 and paused is not None:
            conn.execute(
                "UPDATE library_folders SET thumbnails_held_at = ?, thumbnails_held_by = ? "
                "WHERE thumbnails_held_at IS NULL",
                (paused[0], paused[1]),
            )
            conn.execute("DELETE FROM resumable_jobs WHERE name = 'thumbnails'")
        if current_version < 47:
            # The step comes before the thumbnails, so a first reading whose
            # wizard was past them when it arrived is past it too: its
            # thumbnails answered, or released with nothing left to ask.
            # Only on the way to 47 - afterwards an import can have its
            # thumbnails answered on the Libraries page and still wait here.
            conn.execute(
                "UPDATE library_imports SET names_answered_at = COALESCE(thumbnails_answered_at, finished_at) "
                "WHERE names_answered_at IS NULL AND review_wanted = 1 AND status = 'finished' "
                "AND (thumbnails_answered_at IS NOT NULL OR NOT EXISTS (SELECT 1 FROM library_folders f "
                "WHERE f.id = library_imports.folder_id AND f.thumbnails_held_at IS NOT NULL))"
            )
        conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
    conn.execute("PRAGMA foreign_keys = ON")
    if 0 < current_version < 107:
        # With the foreign keys on: a row's marks, colors and checks go with it
        # by their cascade, and a print linked to it forgets it. A crash right
        # here leaves the rows to the next reading of each pack.
        logger.info(
            "schema 107: %d sliced .gcode.3mf files are no longer counted as models", _sliced_plates_are_no_models(conn)
        )
    # After the version bump and outside the transaction above, because
    # this one commits in chunks so it can survive an interrupt. Safe in
    # that order: both halves are idempotent and both are keyed on the
    # old shape still being there, so a crash between the bump and the
    # move is simply resumed at the next startup.
    # Same placement and the same reason as the two below: after the
    # version bump, outside that transaction, and keyed on the state
    # rather than on the version - so an interrupt mid-build is resumed
    # at the next startup instead of leaving a half-filled index behind a
    # version number that says it is done.
    _build_search_index_if_missing(conn)

    moved = _move_thumbnails_into_the_images_database(conn)
    moved += _move_cover_images_into_the_images_database(conn)
    if moved:
        # Dropping a table frees its pages INSIDE the file and does not
        # shrink it, so without this the item's own headline - the
        # library file stays small - would be true of what it holds and
        # false of what `ls` says. Measured on the production database:
        # 463.6 MB of mostly-empty file becomes 3.1 MB in **0.1 s**,
        # paid once, on the startup that does the move.
        conn.commit()
        conn.execute("VACUUM")
        logger.info("schema 19: reclaimed the space the moved images left behind")

    # Last, on this path: it reads tables the migration above may only
    # just have created (on a new database, `models` does not exist until
    # _SCHEMA_SQL has run). Nothing between the start of this function
    # and here adds a model, so no id can have been reused yet.
    _reconcile_image_store(conn)
    _ensure_database_id(conn)
    # After it, then: this adds models.
    _sync_model_kinds(conn)
    if updating:
        logger.info("The database is updated.")


def _ensure_material_columns_are_not_called_filament(conn: sqlite3.Connection) -> None:
    """Schema 23: `filament_cm3/_g/_cost` become `material_*`.

    A resin job states a volume, a weight and a price like an FDM one
    does, in the same units, and putting them in a column called
    `filament_` would leave a number nobody could read without also
    knowing the row's technology - in a table whose whole point is that
    it reads straight.

    Keyed on the columns rather than on the version, like every other
    migration here, so replaying it is a no-op. RENAME COLUMN and not a
    table rebuild: it preserves the rows, the indexes and the one
    confirmed thing in these tables a re-scan cannot reproduce.
    """
    existing = {row[1] for row in conn.execute("PRAGMA table_info(print_jobs)")}
    renames = (
        ("filament_cm3", "material_cm3"),
        ("filament_g", "material_g"),
        ("filament_cost", "material_cost"),
    )
    for old, new in renames:
        if old in existing and new not in existing:
            conn.execute(f"ALTER TABLE print_jobs RENAME COLUMN {old} TO {new}")


def _ensure_confirmed_links_use_their_own_column(conn: sqlite3.Connection) -> None:
    """Schema 22: move `link_state = 'confirmed'` onto `confirmed_at`.

    Keyed on the DATA rather than on the version, like every other
    migration here, so replaying it is a no-op. The outcome a confirmed
    row carried is recovered from what it actually points at, which is
    the only place it was ever really recorded.

    The timestamp is now() and not the real one, which is honest about
    what is knowable: schema 21 never stored when a person answered. It
    is a migration artefact for rows that predate the column, and every
    row after it carries the real thing.
    """
    rows = conn.execute("SELECT COUNT(*) FROM print_job_objects WHERE link_state = 'confirmed'")
    if not rows.fetchone()[0]:
        return
    conn.execute(
        """
        UPDATE print_job_objects
        SET link_state = CASE WHEN pack_id IS NOT NULL THEN 'unique' ELSE 'unmatched' END,
            confirmed_at = ?
        WHERE link_state = 'confirmed'
        """,
        (_now_iso(),),
    )
