"""A model's colours (schema 91): what rendering/project_colours.py read of a
slicer project's `.3mf`, kept per model so that no page opens a file.

Written by the thumbnails, which read a `.3mf`'s colours as they draw it,
and by Refresh library's Colours stage, which reads those drawn before
(execution/colour_reading.py). Both write only while the model is the file
they read, as record_reading does; a reading that finds the file changed
lets both go (model_file_changed), and so does an extension changed
(rename_in_pack).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from omnichest3d.library_db.common import _now_iso

#: The outcomes, as rendering/project_colours.py names them.
COLOURS_OUTCOME = "colours"


def record_project_colours(conn: sqlite3.Connection, model_id: int, size_bytes: int, reading: Any) -> bool:
    """What a reading of the model's file found (a ProjectReading: its
    `outcome`, `colours` and `detail`), in the caller's transaction, and
    only while the model is `size_bytes` long. Whether it was written."""
    if conn.execute("SELECT 1 FROM models WHERE id = ? AND size_bytes = ?", (model_id, size_bytes)).fetchone() is None:
        return False
    conn.execute("DELETE FROM model_colours WHERE model_id = ?", (model_id,))
    conn.execute(
        "INSERT OR REPLACE INTO model_colour_readings (model_id, outcome, detail, read_at) VALUES (?, ?, ?, ?)",
        (model_id, reading.outcome, reading.detail or "", _now_iso()),
    )
    conn.executemany(
        "INSERT INTO model_colours (model_id, slot, code, others, material, filament, plates, together, opacity) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                model_id,
                colour.slot,
                colour.code,
                " ".join(colour.others),
                colour.material,
                colour.filament,
                ",".join(str(plate) for plate in colour.plates),
                colour.together,
                colour.opacity,
            )
            for colour in reading.colours
        ],
    )
    return True


def colours_of_models(conn: sqlite3.Connection, model_ids: Iterable[int]) -> dict[int, list[sqlite3.Row]]:
    """{model id: its colours, by slot} for the models given that have
    any: the pack page's rows, a chunk at a time."""
    ids = list(model_ids)
    found: dict[int, list[sqlite3.Row]] = {}
    # In slices under SQLite's variable limit; a chunk is 200 rows.
    for start in range(0, len(ids), 500):
        part = ids[start : start + 500]
        rows = conn.execute(
            f"SELECT * FROM model_colours WHERE model_id IN ({','.join('?' * len(part))}) ORDER BY model_id, slot",
            part,
        ).fetchall()
        for row in rows:
            found.setdefault(row["model_id"], []).append(row)
    return found


def colours_in_folder(conn: sqlite3.Connection, pack_id: int, folder: str | None) -> bool:
    """Whether a model in the pack's `folder`, the subtree the pack page
    shows (None: the whole pack), has colours: the page's colour column
    shows only then. The search box is not asked, so typing never makes
    the column come or go."""
    params: list = [pack_id]
    below = ""
    if folder:
        prefix = folder + "/"
        below = " AND substr(m.relative_path, 1, ?) = ?"
        params += [len(prefix), prefix]
    return bool(
        conn.execute(
            "SELECT EXISTS (SELECT 1 FROM models m CROSS JOIN model_colour_readings r ON r.model_id = m.id "
            f"WHERE m.pack_id = ? AND r.outcome = '{COLOURS_OUTCOME}'{below})",
            params,
        ).fetchone()[0]
    )


#: The `.3mf` models of one library whose colours are not read, or are to be
#: read again, among those the thumbnails have drawn or tried to: the rest are read as they are
#: drawn. A pack gone from its share is not read.
_TO_READ = """
    FROM models m
    CROSS JOIN packs p ON p.id = m.pack_id
    WHERE p.folder_id = ? AND p.missing_since IS NULL AND m.ext = '3mf'
    AND NOT EXISTS (SELECT 1 FROM model_colour_readings r WHERE r.model_id = m.id AND NOT r.read_again)
    AND (
        EXISTS (SELECT 1 FROM thumbnails t WHERE t.model_id = m.id)
        OR EXISTS (SELECT 1 FROM thumbnail_failures f WHERE f.model_id = m.id)
    )
"""


def count_colours_to_read(conn: sqlite3.Connection, folder_id: int) -> int:
    return conn.execute(f"SELECT COUNT(*) {_TO_READ}", (folder_id,)).fetchone()[0]


def colours_to_read(conn: sqlite3.Connection, folder_id: int) -> list[sqlite3.Row]:
    """count_colours_to_read's models, in the order their folders lie in
    on the share."""
    return conn.execute(
        f"SELECT m.id, m.pack_id, m.relative_path, m.ext, m.size_bytes, p.stl_out_path {_TO_READ} "
        "ORDER BY p.stl_out_path, m.relative_path",
        (folder_id,),
    ).fetchall()


def colour_reading(conn: sqlite3.Connection, model_id: int) -> sqlite3.Row | None:
    """The model's reading, or None when its colours are not read."""
    return conn.execute("SELECT * FROM model_colour_readings WHERE model_id = ?", (model_id,)).fetchone()


# --- colour templates (schema 92) ---


@dataclass(frozen=True)
class TemplatePick:
    """One of a template's picks: the file's colour then, and the Spoolman
    filament picked for it with its copy, or none. `colours` with no
    `filament_id` is a colour with no filament behind it: a saved print's
    own, under its filament's name or material, or one picked on the 3D
    view, with neither. `opacity` is the one set there for a filament, None
    for the filament's own."""

    slot: int
    file_code: str
    filament_id: int | None = None
    colours: str = ""
    brand: str = ""
    name: str = ""
    material: str = ""
    opacity: float | None = None


def colour_templates(conn: sqlite3.Connection, model_id: int) -> list[tuple[sqlite3.Row, list[TemplatePick]]]:
    """The model's templates in the order they were made, each with its
    picks by slot."""
    templates = conn.execute(
        "SELECT * FROM colour_templates WHERE model_id = ? ORDER BY id", (model_id,)
    ).fetchall()
    picks: dict[int, list[TemplatePick]] = {}
    for row in conn.execute(
        "SELECT p.* FROM colour_template_picks p JOIN colour_templates t ON t.id = p.template_id "
        "WHERE t.model_id = ? ORDER BY p.template_id, p.slot",
        (model_id,),
    ):
        picks.setdefault(row["template_id"], []).append(
            TemplatePick(
                row["slot"],
                row["file_code"],
                row["filament_id"],
                row["colours"],
                row["brand"],
                row["name"],
                row["material"],
                row["opacity"],
            )
        )
    return [(template, picks.get(template["id"], [])) for template in templates]


def colour_template(conn: sqlite3.Connection, template_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM colour_templates WHERE id = ?", (template_id,)).fetchone()


def add_colour_template(
    conn: sqlite3.Connection,
    model_id: int,
    name: str,
    picks: Iterable[TemplatePick],
    *,
    user_id: int | None,
    from_print: tuple[int, str] | None = None,
) -> int:
    """A template for the model, made by `user_id`, or added by a saved
    print, `from_print` being its job's id and when its file was saved. Its
    id."""
    job_id, saved = from_print if from_print is not None else (None, None)
    with conn:
        template_id = conn.execute(
            "INSERT INTO colour_templates (model_id, name, made_by, made_at, from_print_job_id, from_print_saved) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (model_id, name.strip(), user_id, _now_iso(), job_id, saved),
        ).lastrowid
        conn.executemany(
            "INSERT INTO colour_template_picks (template_id, slot, file_code, filament_id, colours, brand, name, "
            "material, opacity) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (template_id, p.slot, p.file_code, p.filament_id, p.colours, p.brand, p.name, p.material, p.opacity)
                for p in picks
            ],
        )
    return template_id


def delete_colour_template(conn: sqlite3.Connection, template_id: int) -> None:
    with conn:
        conn.execute("DELETE FROM colour_templates WHERE id = ?", (template_id,))


def set_colour_template_printed(conn: sqlite3.Connection, template_id: int, printed: bool) -> None:
    """Ticks Printed on a template, with the moment, or unticks it: only ever a person, never a
    print. Ticked, its file is marked printed too, as "a child of the file itself"; unticked, the
    file's mark is left as it is."""
    with conn:
        if printed:
            conn.execute("UPDATE colour_templates SET printed_at = ? WHERE id = ?", (_now_iso(), template_id))
            conn.execute(
                "UPDATE models SET printed_status = 'successful' "
                "WHERE id = (SELECT model_id FROM colour_templates WHERE id = ?)",
                (template_id,),
            )
        else:
            conn.execute("UPDATE colour_templates SET printed_at = NULL WHERE id = ?", (template_id,))
