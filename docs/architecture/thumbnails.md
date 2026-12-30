# Thumbnails and models

## Synopsis

The tool reads the shape of a model, draws a picture of the model, and stores the
picture in the database. The same readers feed the 3D view. A library can hold hundreds
of thousands of models, some of them damaged and some larger than the memory of the
server, so most of the rules here are about what happens when a file is not what it
should be.

| Section | |
|---|---|
| [What counts as a model](#what-counts-as-a-model) | Formats with a picture and without |
| [STL reading and thumbnails](#stl-reading-and-thumbnails) | How a file becomes a picture |
| [Other formats](#other-formats) | Meshes, containers, and pictures that a program saved |
| [The drawing pass](#the-drawing-pass) | Workers, memory, time, and models that fail |
| [Where the pictures are](#where-the-pictures-are) | The database and the `_img_` folders |
| [Mislabeled files](#mislabeled-files) | A file whose content contradicts its name |
| [Corrupted files](#corrupted-files) | What is marked, and what is not |
| [Pack covers](#pack-covers) | Which picture stands for a pack |
| [The 3D view](#the-3d-view) | What the server sends and what the browser draws |
| [Which way is up](#which-way-is-up) | Turning a model without changing its file |
| [Where the code is](#where-the-code-is) | The modules |

## What counts as a model

**A model is a file for which people keep a pack**, and not only what the tool can draw.
A pack with one OpenSCAD file is a pack like any other. If the tool counted no model in
such a pack, the search would not find the pack. So `constants.py` lists more model
formats than there are readers, and a format without a reader gets a placeholder. A
sliced print file is not a model: it is the instructions for one print, and has [a page
of its own](printers.md).

## STL reading and thumbnails

`numpy-stl` reads the file, and VTK draws it on the processor, without a screen or a
graphics card. VTK's own STL reader is not used, because it returns nothing for some
valid files.

- **The content decides if a file is what its name says**, before a reader opens it.
  Almost any bytes can be read as a binary STL. A picture named `.stl` would be drawn as
  noise, and a wrong picture is worse than no picture.
- **No model is simplified.** Leaving out triangles of an STL makes holes in the model.
- **A damaged file is drawn from its sound part**, so that scrambled numbers far away do
  not make the model a dot.
- **The picture is cropped after drawing**, so that every model fills its tile.
- **The number of triangles in the header is not trusted.** Some programs write a wrong
  number. If the size of the file and its content agree on another number, the tool uses
  that number.
- **A text STL is read by the tool's own reader**, which keeps every complete triangle
  in a file that ends too early.

## Other formats

| How | Formats |
|---|---|
| Read by the tool | STL, OBJ, 3MF, and formats that pack a mesh into a container, such as AMF and CHITUBOX |
| Read by ufbx | FBX, and by assimp if ufbx cannot |
| Read by assimp | Blender, Collada, glTF, PLY, 3DS and others |
| Read by OpenCASCADE, through `cascadio` | STEP and IGES |
| A picture that the program saved in the file | Lychee, SketchUp, Cinema 4D, 3ds Max, ZBrush, SolidWorks, Fusion and others |

**A reader was added only after it had read downloaded files of its format**, and their
pictures had been looked at. The manual lists [every
format](../manual/model-formats.md).

- **A 3MF shows its own picture, if the file holds a picture.** Slicers save such a
  picture, and reading the picture costs almost nothing.
- **Which way is up is decided for each format**, by drawing downloaded files both ways.
  OBJ files are turned a quarter, because most programs that write them take Y as up.
- **A lone cube from a Blender file is refused.** The reader returns such a cube when it
  cannot read the model in the file.
- **A container has a limit on what it may unpack to.** A small file can hold gigabytes
  of zeros.

**The mesh of a 3MF is XML**, with one element for each point and each triangle, and a
large file holds more than a gigabyte of such text.

- **A small C library reads the points and the triangles** from the text, while the file
  is unpacked. An XML parser made a Python object of each element, and needed 45 seconds
  for 15 million triangles. The library needs less than 2 seconds, and holds only the
  numbers.
- **The XML parser reads the rest**: the objects, the parts and the places on the build
  plate.
- **The library refuses what it does not know**, such as a comment between two points or
  text in UTF-16. The XML parser then reads that part of the file alone, and says what is
  wrong with a damaged file. The library never has to guess.

**A STEP or IGES file holds exact surfaces and no triangles.** A CAD kernel cuts the
surfaces into triangles that lie at most 0.01 mm from the surface.

- **The kernel runs in a program of its own**, with a limit of memory and of time. The
  program may open no file and no connection. The size of a file says little about its
  triangles: a file of 2 MB became 136 MB of mesh.
- **A file that needs too much memory or time is read at 0.1 mm instead.** The 3D view
  says so. An upright copy is never made at 0.1 mm, because people print that copy.
- **A thumbnail is read with one processor core, and the 3D view with all cores.** All
  cores need up to six times the memory for the same triangles. Several thumbnails are
  drawn at once, and a user waits for the 3D view.

## The drawing pass

One job draws every model that has no picture, library by library, in the order in which
the pages list them. The job can be safely interrupted, since each picture is saved as
soon as it is drawn. Models that arrive during the job are found when the job's list is
empty.

**The drawing happens in processes of their own.** Only the server writes to the
database. A file that crashes a reader, or needs more memory than there is, costs one
process and one picture.

**Memory is counted before a model is opened.** Each format has a measured factor: a
binary STL needs about six times its size. All drawings together may use 75% of the
memory that is free at that moment, unless Settings says otherwise. A model waits until
its drawing fits beside the drawings that run. A model that would not fit alone is not
opened, and the page says how much memory the model needs. The size of a STEP or IGES
file does not tell its memory, so the limit is given to the CAD kernel, which stops
there.

**Time is limited too**: ten minutes, and more for a large file. A model that takes
longer is drawn once more with simpler shading.

**A failure is recorded with its reason**, and counts as long as the file and the tool's
way of drawing are the same. A changed file is tried again, and so is every failure
after an update that draws better. A model is not tried again if the server stopped
twice while it was drawn, or if it ran out of memory twice. Otherwise one file could
restart a server all night.

**A library's thumbnails can be paused**, for as long as someone sorts it. No part of
the tool draws a paused library: not a run, not a restart.

**Only one program draws at a time.** The command in a terminal and the server share a
lock.

## Where the pictures are

- **Small pictures are WebP, in `thumbnails.db`.** One file for each of a million models
  would burden any disk, and only the tool reads them.
- **Large pictures are JPEG, in a folder `_img_` beside the models.** People browse the
  share with other programs, and every program opens a JPEG. A setting turns the large
  pictures off.
- **A picture that came with the archive is the maker's**, although it lies in an
  `_img_` folder. A run notes which pictures came with the archive, and the tool never
  writes over a maker's picture.
- **Two models with one name have two pictures.** `Base.stl` and `Base.obj` would both
  be `Base.jpg`, so the second picture takes the whole file name, such as
  `Base.obj.jpg`.
- **Nothing is written through a link**, and nothing into a pack that is gone.

## Mislabeled files

**A file whose content contradicts its extension gets the right extension.** The bytes
are not changed. A picture named `.stl` would otherwise be counted as a model for good.

- **Only a clear signature counts**: at least three bytes, or a structure that fits the
  whole file. A name in the free text of an STL's header can look like the start of a
  picture.
- **Pictures are left alone among themselves.** A PNG named `.jpg` opens everywhere.
- **A format with several extensions keeps the extension of the file**, and a format
  that is a zip inside, such as 3MF, is not called a zip.
- **A new download is corrected before it is filed.** A library is corrected in the
  clean-up step **Extensions and dates**, after a list.

A model that becomes another format of model keeps its row, with all that people set on
it.

## Corrupted files

| Mark | Meaning |
|---|---|
| Holds no model | The content is not a model of any kind |
| Empty | A header, and nothing after it |
| Cut short | The file ends before its content does |
| Damaged | Part of the numbers are scrambled |

**A sound file must never be marked, even if a damaged file is missed.** Someone may
delete a whole set for one marked part. So every rule was tried on whole libraries, and
a rule that marked a sound file was loosened. A wrong count in a header, missing normals
and a missing last line are not marked.

- **The judgment is made while the file is read for its picture**, so it costs no second
  reading. STL, OBJ, 3MF and Blender files are judged.
- **A marked model shows no picture and no 3D view.** A picture of the sound part would
  look like a whole model.
- **Nothing is deleted.** The mark is for people, on the pack and on the model.

## Pack covers

A cover is a picture in the pack. The first rule that fits decides:

1. A picture or a video that an admin chose.
2. A video at the top of the pack, with the name of the pack. A setting puts videos
   last.
3. A picture at the top with the name of the pack.
4. The only picture at the top.
5. The first of several pictures at the top, in the order in which people sort names.
6. If there is no picture at the top, the picture in the nearest folder below.

Without a picture, the page shows the thumbnail of the pack's first model.

- **A picture that several packs share is nobody's cover.** Such a picture is the
  maker's logo. Two copies of one pack count as one here, and a picture with the pack's
  own name is exempt.
- **A picture from the download folder belongs to its archive.** A run copies the
  picture into the pack under the pack's name, so that rule 3 finds it.
- **A video is shown by one frame**, taken about a third of the way in, and plays under
  the pointer.
- **An admin's choice survives every reading.** The tool draws the chosen picture before
  saving the choice, so a picture that cannot be opened is refused at once.

## The 3D view

The browser draws with three.js, and the server sends every format as a binary STL. The
server's readers are used so that the 3D view and the thumbnail show the same.

- **A conversion runs in a process of its own**, one at a time. Four requests may wait,
  for a minute at most. More would take all the connections that the server has for its
  pages.
- **The parts of a 3MF are read side by side**, with every processor core, because a user
  waits for the 3D view. Thumbnails read one part after another, since several thumbnails
  are drawn at once.
- **A converted model is kept** in a folder with a fixed size, and the longest unused go
  first. The browser asks each time if its copy is still current.
- **Two limits protect two computers**: the memory of the server, and the browser tab of
  the reader. The limit for the browser tab does not depend on the server, so this limit
  is a fixed size.
- **A model that is too large is refused and not reduced.** Reduced models lost the
  detail for which someone opens a 3D view. A STEP or IGES file read at 0.1 mm keeps
  every part, and only its curves are coarser.
- **The camera's near and far limits are set for each frame**, from the model, the grid
  and the camera's place. Fixed limits cut a model open when a user zooms in. A near
  limit that is always tiny would make thin color layers flicker, since the graphics
  card tells depths apart in a fixed number of steps.

A slicer's project is drawn in its colors, as [A project's colors](project-colors.md)
says. A STEP file is drawn in the colors of its parts. These colors travel in the mesh
itself, in the numbers of each triangle that a binary STL leaves unused, and are not
kept in the database.

## Which way is up

An admin can turn a model by 90° about each axis and save the turn. **The file is never
changed**, since other programs read it. The turn is a column in the database, and the
thumbnail, the large picture and the 3D view apply it. **Upright** downloads a turned
copy as an STL, under a name that says so.

## Where the code is

| Module | Holds |
|---|---|
| `rendering/stl_thumbnail.py`, `rendering/mesh_render.py` | Reading an STL, and drawing |
| `rendering/obj_thumbnail.py`, `rendering/threemf_mesh.py`, `rendering/threemf_text.py`, `rendering/native/threemf_scan.c`, `rendering/fbx_mesh.py`, `rendering/assimp_thumbnail.py`, `rendering/container_meshes.py`, `rendering/cad_mesh.py` | Other meshes |
| `rendering/embedded_preview.py`, `rendering/saved_pictures.py` | Pictures that a program saved |
| `rendering/file_kind.py`, `content_kinds.py`, `execution/mislabeled.py`, `execution/wrong_extensions.py` | What a file is, and its right name |
| `rendering/integrity.py`, `execution/model_checks.py` | Corrupted files |
| `execution/thumbnailing.py`, `execution/drawing_turn.py`, `config.py` | The drawing pass, its lock, and the factors for memory |
| `previews_folder.py`, `execution/model_previews.py`, `execution/shared_previews.py` | The `_img_` folders |
| `execution/covers.py` | Covers |
| `webui/mesh_export.py`, `webui/mesh_cache.py`, `webui/viewer.py`, `webui/static/viewer.js` | The 3D view |
| `orientation.py`, `webui/thumbnail_render.py` | Turning a model |
