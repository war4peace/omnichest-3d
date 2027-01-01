"""What a saved print gives its project's colours.

A Bambu sliced file (`.gcode.3mf`, rendering/gcode3mf_metadata.py) says
which of its project's filaments its parts used, by number, and each
one's colour. When the file is found to be a print of a `.3mf` project
whose colours the library has read, and it used two of those colours or
more, it adds the project a colour template "From a print", unless a
template of the project has its colours already.

**Which project**. A sliced file names the parts inside it, not its
project, so the plate's links (execution/print_links.py) never reach the
`.3mf`. In the file's own folder, inside a pack: the project of the same
name, without Bambu's "_plate_N"; otherwise the only project there. Away
from its project, as on a share of prints: a project of that name found
once in all libraries. Otherwise none, asked again on the next pass,
since a project may arrive later. Of the libraries' 18 sliced files, 14
sit beside their folder's only project ("Marina Mask - GCODE.gcode.3mf",
"Marina Mask - Bambu Studio Project.3mf"), 3 carry their project's name
("Skyfighter - Front_plate_1.gcode.3mf", "Skyfighter
- Front.3mf"), and one sits among 20 projects with no name of its own
there.

**Which colours.** Those of the project's own colours, by number: a
filament the project's colours do not have, such as one printing only
supports, is left out (two of the 18 print supports in a filament of
their own).

**"The same colours"**: each colour the print used is within *Same colour
within* of the template's pick for it. Each colour of a template from a
print is a Spoolman filament of the same colour, of the print's material
where there is one, or else the print's own colour and filament name.

**Nothing is ticked**: a print file does not say that the print started,
or that it came out. Its template's Printed stays unticked, and the
file's own mark is a person's.

**Once a print** (`print_job_projects`): its colours given, a template a
person deletes is not added again; a file read again with other bytes,
or a project gone, is given again.

Imports webui/colour_matches.py, which is pure (its build() reads
nothing), for the filaments as the colours pop-up sees them.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path

from omnichest3d import colour_difference, library_db, needed, settings, spoolman
from omnichest3d.cancellation import is_cancelled
from omnichest3d.config import Config
from omnichest3d.constants import SLICED_3MF_ENDING
from omnichest3d.webui import colour_matches

logger = logging.getLogger(__name__)

_SLICED = re.compile(r"(_plate_\d+)?\.gcode\.3mf$", re.IGNORECASE)


@dataclass
class GivenResult:
    #: Sliced prints using two colours or more, waiting for a project.
    considered: int = 0
    #: Templates "From a print" added.
    added: int = 0
    #: Prints whose colours a template of their project had already.
    had: int = 0


def is_sliced(name: str) -> bool:
    return name.lower().endswith(SLICED_3MF_ENDING)


def _stem(name: str) -> str:
    """A sliced file's name as its project's would be, without ".3mf"."""
    return _SLICED.sub("", name).casefold()


def _folder(relative_path: str) -> str:
    return relative_path.rsplit("/", 1)[0] if "/" in relative_path else ""


def _project_name(relative_path: str) -> str | None:
    """A project's name without ".3mf", or None for what is not a project."""
    name = relative_path.rsplit("/", 1)[-1]
    if is_sliced(name) or not name.lower().endswith(".3mf"):
        return None
    return name[:-4].casefold()


def give_to_projects(config: Config, *, cancel: threading.Event | None = None) -> GivenResult:
    """Give every sliced print waiting its project's template. Safe to run
    at any time, and twice: a print is given once."""
    result = GivenResult()
    conn = library_db.connect(config.database_path)
    try:
        library_db.initialize_schema(conn)
        waiting = conn.execute(
            "SELECT j.id, j.path, j.modified_at FROM print_jobs j "
            "WHERE NOT EXISTS (SELECT 1 FROM print_job_projects p WHERE p.print_job_id = j.id) "
            "AND (SELECT COUNT(DISTINCT f.colour) FROM print_job_filaments f "
            "     WHERE f.print_job_id = j.id AND f.colour <> '') >= 2"
        ).fetchall()
        result.considered = len(waiting)
        if not waiting:
            return result
        finder = _Projects(conn)
        giver = _Giver(config, conn)
        for job in waiting:
            if is_cancelled(cancel):
                break
            model_id = finder.of(job["path"])
            if model_id is not None:
                giver.give(job, model_id, result)
    finally:
        conn.close()
    return result


def describe_result(result: GivenResult) -> list[str]:
    """The line the print archive's summary ends with, when a print added
    a template."""
    if not result.added:
        return []
    if result.added == 1:
        return ["1 saved print added a color template to its project."]
    return [f"{result.added} saved prints added a color template to their projects."]


class _Projects:
    """Which project a sliced file is of."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.packs = {row["stl_out_path"]: row["id"] for row in conn.execute("SELECT id, stl_out_path FROM packs")}
        self._by_name: dict[str, list[int]] | None = None

    def of(self, job_path: str) -> int | None:
        path = Path(job_path)
        stem = _stem(path.name)
        for parent in path.parents:
            pack_id = self.packs.get(str(parent))
            if pack_id is None:
                continue
            folder = path.parent.relative_to(parent).as_posix()
            folder = "" if folder == "." else folder
            projects = [
                (row["id"], name)
                for row in self.conn.execute(
                    "SELECT id, relative_path FROM models WHERE pack_id = ? AND ext = '3mf'", (pack_id,)
                )
                if _folder(row["relative_path"]) == folder and (name := _project_name(row["relative_path"])) is not None
            ]
            named = [model_id for model_id, name in projects if name == stem]
            if len(named) == 1:
                return named[0]
            if not named and len(projects) == 1:
                return projects[0][0]
            break
        found = self.by_name().get(stem, [])
        return found[0] if len(found) == 1 else None

    def by_name(self) -> dict[str, list[int]]:
        """Every project in the libraries by its name: one pass over the
        models, as print_links reads them, the first time a print needs it."""
        if self._by_name is None:
            self._by_name = {}
            for row in self.conn.execute("SELECT id, relative_path FROM models WHERE ext = '3mf'"):
                name = _project_name(row["relative_path"])
                if name is not None:
                    self._by_name.setdefault(name, []).append(row["id"])
        return self._by_name


class _Giver:
    """A print's colours given to its project."""

    def __init__(self, config: Config, conn: sqlite3.Connection) -> None:
        self.config = config
        self.conn = conn
        self.same = settings.saved_or_default(conn, settings.COLOUR_SAME)
        self.materials = colour_matches.Materials(settings.saved_or_default(conn, settings.MATERIALS_ALIKE))
        self._filaments: list[colour_matches.Filament] | None = None

    def give(self, job: sqlite3.Row, model_id: int, result: GivenResult) -> None:
        colours = library_db.colours_of_models(self.conn, [model_id]).get(model_id, [])
        if not colours:
            # A project with no colours read, or one: asked again, in
            # case it is read with colours later.
            return
        slots = {colour["slot"] for colour in colours}
        used = {
            row["slot"]: row
            for row in self.conn.execute(
                "SELECT slot, colour, material, name FROM print_job_filaments WHERE print_job_id = ? ORDER BY slot",
                (job["id"],),
            )
            if row["slot"] in slots and row["colour"]
        }
        if len({row["colour"] for row in used.values()}) >= 2:
            templates = library_db.colour_templates(self.conn, model_id)
            if any(self._same(picks, used) for _template, picks in templates):
                result.had += 1
            else:
                library_db.add_colour_template(
                    self.conn,
                    model_id,
                    "",
                    [self._pick(colour, used.get(colour["slot"])) for colour in colours],
                    user_id=None,
                    from_print=(job["id"], job["modified_at"]),
                )
                result.added += 1
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO print_job_projects (print_job_id, model_id) VALUES (?, ?)",
                (job["id"], model_id),
            )

    def _same(self, picks: list[library_db.TemplatePick], used: dict) -> bool:
        by_slot = {pick.slot: pick for pick in picks}
        for slot, row in used.items():
            pick = by_slot.get(slot)
            if pick is None or not pick.colours:
                return False
            code = "#" + pick.colours.split()[0].split(":")[0]
            try:
                if colour_difference.difference(code, row["colour"]) > self.same:
                    return False
            except ValueError:
                return False
        return True

    def _pick(self, colour: sqlite3.Row, row: sqlite3.Row | None) -> library_db.TemplatePick:
        file_code = " ".join(colour_matches.codes_of(colour))
        if row is None:
            return library_db.TemplatePick(colour["slot"], file_code)
        kind = self.materials.of(row["material"])
        near = [
            (filament.kind != kind, round(found, 1), not filament.in_stock, filament.name.casefold(), filament)
            for filament in self.filaments()
            if (found := filament.difference(row["colour"])) is not None and found <= self.same
        ]
        if near:
            filament = min(near, key=lambda item: item[:4])[4]
            return library_db.TemplatePick(
                colour["slot"],
                file_code,
                filament.id,
                colour_matches.copied_colours(filament),
                filament.brand,
                filament.own_name or filament.name,
                filament.material,
            )
        return library_db.TemplatePick(
            colour["slot"], file_code, None, f"{row['colour'][1:]}:1", "", own_name(row["name"]), row["material"]
        )

    def filaments(self) -> list[colour_matches.Filament]:
        """Spoolman's filaments, read once a pass, the first time a print
        needs them; none when there is no Spoolman, or it does not answer,
        and every colour is then the print's own."""
        if self._filaments is None:
            self._filaments = []
            address = settings.current(settings.SPOOLMAN_URL, self.config, self.conn).value
            if address:
                try:
                    inventory = spoolman.read_inventory(address)
                except spoolman.SpoolmanError as e:
                    needed.tell(needed.SPOOLMAN)
                    logger.warning("saved prints: Spoolman did not answer, so their own colors are kept: %s", e)
                else:
                    self._filaments = colour_matches.filaments_of(inventory, self.materials)
        return self._filaments


def own_name(profile: str) -> str:
    """A filament profile's name without its printer: "Bambu PLA Basic
    @BBL X1C" is "Bambu PLA Basic"."""
    return profile.split(" @", 1)[0].strip()
