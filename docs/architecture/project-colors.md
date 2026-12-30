# A project's colors

## Synopsis

A slicer's project, a `.3mf`, says which colors the print uses. The tool shows these
colors on the pack's page, names the filaments from [Spoolman](filaments.md) that come
nearest to each color, and draws the model in those colors. A user can see what to buy
without opening a slicer.

| Section | |
|---|---|
| [What a print uses](#what-a-print-uses) | From the project's list to the colors that are printed |
| [When a file is read](#when-a-file-is-read) | Where the colors are kept, and when they are read again |
| [Matching with the filaments](#matching-with-the-filaments) | What is recommended for a color, and what is not |
| [The colors window](#the-colors-window) | How the boxes of the window keep their values |
| [Color templates](#color-templates) | Choices that are kept, and what they survive |
| [Colors from a saved print](#colors-from-a-saved-print) | What a sliced file adds to its project |
| [The 3D view in color](#the-3d-view-in-color) | How a model is drawn in its filaments |
| [Where the code is](#where-the-code-is) | The modules |

## What a print uses

**The list in the file is not the answer.** A project lists all the filaments that were
loaded in the slicer, and often uses two of twelve. The tool finds the filaments that
the print uses: the filament of each part, of a modifier, of a layer range, of a change
at a layer, and each filament painted onto the triangles. The paint is read in the
slicers' own code. A part that is painted all over does not use its own filament.
Supports and the wipe tower are no color of the model.

**The tool shows the same color as the slicer.** PrusaSlicer has a color for each
extruder beside the color of the filament, and draws with the extruder's color if that
color is set.

**A single color is not shown.** A project that uses a single color has nothing to
choose, so the page shows nothing. The page also shows no colors for a `.3mf` from a
design program, whose colors name no material.

**Colors are printed together or apart.** Colors on one object, painted or as its parts,
meet in the print and must bond, so these colors form a group. A color that is only ever
an object of its own belongs to no group.

## When a file is read

The worker that draws a file's thumbnail reads its colors too, so every new or changed
file is read once. A refresh of the library reads the files that were drawn before the
tool could read colors. The database keeps the colors of each file. For the other files,
the database keeps a note that the file has no colors or could not be read. **No page
ever opens a file for its colors.**

A file with fewer than two listed colors is settled by its settings alone. For a file
with more colors, the tool reads the meshes in pieces, so a large model costs time and
not memory.

A changed file loses its colors until it is read again. A file whose reading failed for
an outside reason, such as a share that did not answer, is read at the next refresh.

## Matching with the filaments

The difference between two colors is CIEDE2000, a measure of how different two colors
look. The two limits, *Same* and *Close*, are set on **Admin / Settings**.

- **Every filament within *Same* is offered.** If no filament is within *Same*, the tool
  offers up to three filaments within *Close*, nearest first. If no filament is within
  *Close*, there is no recommendation.
- **A filament counts only if one of its spools is not empty.** A filament whose spools
  are all empty can be chosen, with a warning. A filament without any spool is never
  shown.
- **A group is matched in one material**, which starts as the file's and can be changed.
  Settings says which other materials bond well together. A color printed apart is
  matched in any material, and of two equally near filaments, the filament in the file's
  material comes first.
- **A color or a filament of several colors is never matched**, because no single
  difference describes it.

Any other filament with a spool can be chosen too. The warning then says what is
different: the color, the material, or the empty spools. The tool never forbids a
choice.

## The colors window

The window is one form. Whenever a box changes, the form asks for itself again with all
its boxes, and the server draws it anew. The server keeps nothing between two changes.
The model's own page holds the same form, which also works without JavaScript.

The tool reads the filaments from Spoolman when the window opens, and works with that
copy until the window closes. Somebody who chooses among twenty filaments therefore
chooses among the same twenty to the end. If Spoolman does not answer, the window shows
the copy and says so. Without a copy, the window shows the colors alone.

## Color templates

A template keeps one choice for each color of one file. All accounts see the templates
of a file. The user who made a template, or an admin, can delete the template.

- **A template keeps a copy of each filament**: its name, brand, material and colors. If
  the filament is deleted in Spoolman, the template still shows it, with a warning.
- **A template belongs to the model, not to its path.** The template stays when the pack
  is moved, renamed or split. If a duplicate file is deleted, its templates go to the
  file that stays. If a file is deleted for good, the pop-up beforehand says how many
  templates go with the file.
- **A template outlives a change of its file**, and is then marked as made for an
  earlier version.
- **A choice can be a color without a filament**, picked in the 3D view. **Use** then
  looks for the filament nearest to that color.
- **Only a user marks a template as printed.** The model is then marked as printed too.
  Taking the mark off the template does not take the mark off the model.

## Colors from a saved print

Bambu's sliced file, `.gcode.3mf`, says which filaments of the project were used. The
tool adds a template *From a print* to the project, unless one with the same colors
exists.

A sliced file does not name its project, so the tool looks for the project: first the
project of the same name in the file's own folder, then the only project there, and then
the only project of that name in all libraries. If no project is found, the tool looks
again after the next scan.

Each color becomes the nearest filament in Spoolman within the limit *Same*, or else the
print's own color. Nothing is marked as printed, because a sliced file does not prove a
print. A template that a user deletes is not added again.

## The 3D view in color

**The server gives each triangle a filament and a plate**, in two bytes of the mesh that
a plain STL leaves unused. A triangle painted in several colors is split along the
slicer's own lines. The colors themselves come with the page. A change of color
therefore sends nothing and touches no triangle, however large the model is. The copy
that a user downloads does not carry the two bytes, because some programs would read
them as colors.

- **The mesh is sorted by plate and by filament**, so each filament of a plate is one
  stretch and one call to the graphics card.
- **Where two parts share a surface, the later part wins**, as in the slicer. Without a
  rule, the surface would flicker between the two colors.
- **A translucent filament shows only its nearest surface.** The solid parts are drawn
  first, and each translucent filament after them, once for its depth and once for its
  color. How much light passes comes from the file or from Spoolman. A filament that is
  only called translucent gets 25% opacity. No filament is drawn with less than 10%
  opacity, since nobody could see a fainter one.
- **Shapes that are not printed are left out**: cut-outs, modifiers and support
  blockers. The thumbnail still shows these shapes.
- **What has no color is gray**: a model of one color, a format other than 3MF and
  STEP, and a file whose colors cannot be read.
- **A STEP file brings its colors in the mesh**, and has no templates: its parts name no
  filament.

Not shown are a color that a modifier gives inside a part, a change of filament at a
layer, and the second color of a filament of several.

A click on a color opens a color wheel and the nearest filaments. The server finds the
nearest filaments, since the server holds the measure for colors. The colors picked are
kept in the page until somebody saves them as a template.

## Where the code is

| Module | Holds |
|---|---|
| `rendering/project_colours.py` | Which colors a project uses |
| `execution/colour_reading.py` | The reading of files that were drawn before |
| `colour_difference.py` | The measure |
| `webui/colour_matches.py` | Recommendations, choices and templates, as the pages show them |
| `execution/print_colours.py`, `rendering/gcode3mf_metadata.py` | The colors of a saved print |
| `rendering/threemf_view.py` | The mesh with its filaments and plates |
| `webui/static/viewer.js`, `webui/static/viewer-picker.js` | The view, and the box that picks a color |
