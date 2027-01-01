"""Shared constants used across discovery, naming, and planning."""

ARCHIVE_EXTS = {"zip", "rar", "7z"}

# Resin-slicer project files (architecture.md, "Print technology, printed
# status, marks").
# Defined here, above MODEL_EXTS, because MODEL_EXTS is built from it -
# see the correction there. RESIN_NAME_SIGNAL, its partner in resin
# auto-detection, still lives further down with the rest of that rule.
RESIN_PROJECT_EXTS = {"lys", "lyt", "chitubox", "form", "fw3d"}
# `.lyt`, Lychee's other scene file (996 in 68 packs of one library, the
# same header as `.lys`, and drawn from the same picture), and `.form`,
# a Formlabs PreForm job (16 in 5 packs) - both resin printers' slicers,
# so a pack holding one is resin the way a `.lys` makes it. And `.fw3d`,
# a Formware 3D project (19 files, `_supported` in their names): a .NET
# `formware_3d.io.FormwareFile` holding the STL it was made from.

# `lys` and `chitubox` come from RESIN_PROJECT_EXTS, so the two sets can
# never drift apart. Outside MODEL_EXTS they would produce zero `models`
# rows: whole packs would register as holding nothing at all, invisible
# to search and to the pack detail page. They are genuine printable
# content, so they are genuine models.
#
# Two consequences worth knowing rather than discovering:
#   - discovery/scanner.py's rule-6 anchor test uses this set, so a
#     loose .lys in stl_dl anchors a LOOSE_FILE_GROUP (a real pack)
#     instead of falling through to ORPHAN (left in stl_dl).
#   - A `.lys`'s GEOMETRY cannot be read, but it carries a 512x512
#     render of the supported model near the end of the file, and 85% of
#     the real ones give it up (rendering/embedded_preview.py). A
#     `.chitubox` is drawn from its mesh
#     (rendering/container_meshes.py). Thumbnailing is driven by
#     execution/thumbnailing.py's _RENDERERS, NOT by this set, so no
#     render work is wasted on them - but the WebUI must render a
#     placeholder rather than a broken image
#     (webui/templates/pack_detail.html).
# Parametric SOURCE files: a model expressed as code rather than as
# geometry. Defined here for the same reason RESIN_PROJECT_EXTS is -
# MODEL_EXTS is built from it, so the two can never drift apart.
#
# `scad` is here on exactly the precedent above: a pack may hold ONE
# OpenSCAD file, a README, a logo and its cover image, and would
# register as holding **zero models**. An .scad is genuine printable
# content: OpenSCAD turns it into an .stl, and unlike a .lys it is the
# most editable form the content ever takes. The consequences match the
# lys/chitubox note above: scanner.py rule 6 lets a loose .scad in
# stl_dl anchor a real pack instead of leaving it there an ORPHAN, and
# there is no renderer for it, which thumbnailing already handles by
# working from _RENDERERS rather than from this set.
SOURCE_MODEL_EXTS = {"scad"}

# AUTHORING files: what a person opens to CHANGE the model, rather than
# the geometry a printer eats. A .blend or a .ztl is the sculpt itself,
# and every one of these exports STL - which is the same test that
# admitted .scad above, applied to formats that hold geometry directly
# instead of code that generates it.
#
# The formats of editing programs, because a pack may hold nothing else. In a
# library of 11,768 packs, 1,175 registered as holding zero models. 1,038 of
# them were correctly empty - a saved vendor preview page, 732 holding nothing
# but images, 582 holding exactly one file. But 92 hold one of these, and the
# folder names say what they are: several are literally "<name> editable", the
# vendor shipping the sculpt beside the print.
#
# In one library these are 9,502 files in 570 packs, usually beside the STLs
# rather than instead of them: a file a user would open in Blender is a model
# whether or not an STL sits next to it.
#
# Consequences, the same three as every previous addition: scanner.py
# rule 6 now lets a loose .blend in stl_dl anchor a real pack instead of
# leaving it there an ORPHAN; none of them can be rendered, which
# thumbnailing already handles by working from _RENDERERS rather than
# from this set; and rendering/file_kind.py needs nothing, because it is
# only ever consulted to explain a render that failed.
#
# Deliberately NOT included, having been looked at in the same pass: `.mtl`
# (7,204 files - an OBJ's material list, not geometry, and 14 packs hold one
# with no mesh at all), `.dsf`/`.duf` (1,316 - DAZ Studio figure assets, which
# are content but not a standalone printable object), and `.gcode`/`.factory`
# (7,511 - a printer job produced FROM a model, so counting it would count the
# same object twice). Two of them are counted all the same, by the rule at
# OTHER_MODEL_EXTS that a model is a model whatever opens it: `.duf` is the file
# a user opens in DAZ Studio, and a Simplify3D `.factory` is a project carrying
# the model itself, not a print job. `.mtl`, `.dsf` and `.gcode` stay out.
#
# Counting `.gcode` as a model would rescue exactly THREE of 11,768 packs from
# registering zero models, while creating 4,320 model rows for objects already
# counted as the STL beside them. A print job is not a model: it has rows of its
# own in the print archive (print_jobs, execution/print_archive.py).
AUTHORING_MODEL_EXTS = {
    "blend", "fbx", "ztl", "zpr", "max", "3ds", "c4d", "skp",
    # By the rule below: Maya (`.mb`, `.ma`), Modo, Meshmixer, ZBrush's
    # project, Pepakura's paper model, and DAZ Studio's `.duf` - the
    # file a user opens to load a figure, an outfit or a prop. A `.dsf`
    # is not one: it is the data a `.duf` loads (1,166 files in 10
    # packs), never opened by itself.
    "mb", "ma", "lxo", "mix", "zbp", "pdo", "duf",
}

# EVERY OTHER MODEL, whatever program opens it. The test is not whether a slicer
# or this tool can open the file, but whether the file holds the model. A pack
# with only `F16.IGS` and `F16.SLDPRT` holds a model, and is not junk. Every
# format here was found in real libraries and identified by its first bytes, not
# by its name:
#
# - engineering CAD, native and exchange - IGES, Parasolid, ACIS, 3DXML,
#   JT, SolidWorks, Inventor, Fusion 360, CATIA, FreeCAD, Rhino, 123D
#   (3,155 Parasolid `.x_t` files alone, in 10 packs);
# - meshes and scenes other programs and games write - Collada, glTF,
#   PLY, VRML, X3D, AMF, USD, Alembic, LightWave, trueSpace, Imagine,
#   DirectX `.x` (1,527 Pokemon models in one pack), Source's `.smd`
#   and `.mdl`, XNALara's `.mesh`, NinjaRipper's `.rip`, MikuMikuDance,
#   VRoid, Metasequoia, Sketchfab's `.osgjs` and Marmoset's `.mview`;
# - a slicer's project, which carries the model beside its settings -
#   Simplify3D's `.factory` (3,550 files in 72 packs), FlashPrint's
#   `.fpp`, Netfabb's `.fabbproject`, Materialise Magics' `.mgx`
#   (`MATZIP` at its start), MakerBot Desktop's `.thing` (a zip of the
#   STLs and a `manifest.json` naming spec.makerbot.com), and `.ags`, a
#   support layout whose program says nothing of itself online - 121
#   files, each beside the `(Supported).stl` it was exported to, each
#   carrying the mesh it supports (`ModifiedMeshDataBase64Gz`).
#
# Still not models: an OBJ's `.mtl` (its materials; the Junk page takes one no
# model uses), a sliced print job - `.gcode` and its resin cousins `.ctb`,
# `.cbddlp`, `.photon`, `.pwmx`, `.pm3m`, and XYZprinting Nobel's `.3wn` (what
# XYZware_Nobel exports for the printer) - which is made FROM a model, and 2D
# drawings (`.dxf`, `.dwg`, `.slddrw`, `.svg`). A Creo or NX part saved as
# `name.prt.1` is not counted either: its extension is the version number.
# Thumbnailing works from execution/thumbnailing._RENDERERS, not from these sets:
# a format with no reader there costs no render work and draws a placeholder, and
# the 3D view offers only what it can draw.
OTHER_MODEL_EXTS = {
    # engineering CAD
    "igs", "iges", "x_t", "x_b", "sat", "3dxml", "jt", "sldprt", "sldasm", "ipt", "iam", "f3d", "f3z",
    "catpart", "catproduct", "fcstd", "3dm", "123dx",
    # meshes and scenes
    "dae", "gltf", "glb", "ply", "wrl", "vrml", "x3d", "amf", "usd", "usda", "usdc", "usdz", "abc", "lwo",
    "cob", "iob", "x", "smd", "mdl", "mesh", "rip", "pmx", "pmd", "vrm", "mqo", "mqoz", "osgjs", "mview",
    # a slicer's project
    "factory", "fpp", "fabbproject", "mgx", "thing", "ags",
}

# PRINT FILES: a sliced job, made FROM a model for one printer - not a
# model, and not junk either: a user can still open one, for example
# `.gcode` in PrusaSlicer's G-code viewer. A pack or a download holding
# one is never one *holding no model* to the Junk page or the pre-check
# (execution/junk.py, planning/modelless_downloads.py). FDM: gcode in its
# spellings and containers - Prusa's binary `.bgcode`, FlashForge's `.gx`,
# Dremel's `.g3drem`, MakerBot's `.x3g`/`.s3g`/`.makerbot`, Zortrax's
# `.zcode`, Ultimaker's `.ufp`, XYZprinting's `.3w`. Resin: each printer
# maker's own - Chitubox's `.ctb`/`.cbddlp`/`.photon`/`.phz`, Anycubic's
# `.pw*`/`.pm*`, Prusa's `.sl1`/`.sl1s`, Elegoo's `.goo`, Phrozen's
# `.prz`, Creality's `.cxdlp`, Longer's `.lgs*`, Voxelab's `.fdg`,
# Uniformation's `.jxs`, Creation Workshop's `.cws`, UVtools' `.uvj`,
# XYZprinting Nobel's `.3wn`, and every other format that UVtools lists
# itself (version 7.2.5; the helper's recipes.go has the same list), so the
# pack page shows each file that UVtools could open. Wider than the print
# archive's PRINT_JOB_SUFFIXES, which is what this tool can read; this is only
# what it must not call junk, so a kind too many costs nothing. One print file
# more has an ending of two parts, SLICED_3MF_ENDING below.
PRINT_FILE_EXTS = frozenset({
    "gcode", "gco", "g", "bgcode", "gx", "g3drem", "x3g", "s3g", "makerbot", "zcode", "ufp", "3w",
    "ctb", "cbddlp", "photon", "photons", "phz", "pwmx", "pwmo", "pwms", "pwma", "pwmb", "pwx", "pw0", "pws",
    "pwc", "pwsq", "dlp", "pm3", "pm3m", "pm3r", "pm4n", "pm5", "pm5s", "sl1", "sl1s", "goo", "prz", "cxdlp",
    "lgs", "lgs30", "lgs120", "lgs4k", "fdg", "jxs", "cws", "uvj", "3wn",
    "dl2p", "pmx2", "px6s", "pm3n", "pmsq", "m5sp", "pm4u", "pm7", "pm7m", "pwsz", "pp1", "pp1m", "n4", "n7", "vdt",
    "cxdlpv4", "nanodlp", "zcodex", "mdlp", "gr1", "svgx", "qdt", "osla", "osf", "vlr",
})

# Bambu Studio's sliced plates, and those of the slicers made from it: G-code,
# the plates' pictures and the settings in the container of a 3MF, whose place
# for the model is empty. A print file, although `3mf` is a model format
# (content_kinds.counted_ext). All 18 in two libraries hold no triangle, and
# every `.3mf` of another name there holds its model, the 12 that carry G-code
# too included.
SLICED_3MF_ENDING = ".gcode.3mf"

MODEL_EXTS = (
    {"stl", "3mf", "step", "stp", "obj"}
    | RESIN_PROJECT_EXTS
    | SOURCE_MODEL_EXTS
    | AUTHORING_MODEL_EXTS
    | OTHER_MODEL_EXTS
)

# What can be a pack's cover image (execution/covers.py). Kept separate
# from ORPHAN_TYPE_BUCKETS' "Image" bucket below, which is a cosmetic
# label for a file this tool has nothing to do with - this set decides
# what gets opened and rendered.
#
# The first four are what the real libraries actually hold: pack-root
# images across one library of 246 packs are 128 .jpg, 112 .png, 50
# .jpeg and 14 .webp, and Puzzles_Props' 107 covers are all .jpg. gif
# and bmp are the obvious neighbours, and Pillow reads both.
# Deliberately no .svg (Pillow cannot read it) and no .heic (needs a
# plugin that is not a dependency).
COVER_IMAGE_EXTS = {"jpg", "jpeg", "png", "webp", "gif", "bmp"}

# What can arrive beside an archive as that pack's video, and become its
# cover through a rendered poster frame (architecture.md, "Pack covers").
# Everything ffmpeg decodes, since the poster is the point - a format
# nothing can play is still a format a frame can be pulled out of.
#
# Measured before choosing: one library of 11,768 packs holds 1,324 video
# files (53.3 GB) across 143 packs - mp4 1,107, gif 153, mpg 29, mov 23,
# avi 10, m4v 1, mkv 1. `gif` is deliberately absent here: it is already
# in COVER_IMAGE_EXTS above, Pillow reads it, and an <img> in the hover
# panel already animates one, so routing it through a video decoder would
# be work with nothing at the end of it.
VIDEO_SIDECAR_EXTS = {"mp4", "m4v", "webm", "mov", "mpg", "mpeg", "avi", "mkv", "wmv"}

# The subset a browser will actually play from a <video> tag. The rest
# get a poster and nothing else - and that costs nothing to explain,
# because the hover panel has no controls to grey out: it shows the
# poster exactly as it would for an image cover.
#
# `mov` is in because the real ones are H.264 in a QuickTime container,
# which every current browser plays; `avi`, `mpg`, `mkv` and `wmv` are
# out because they generally are not, and offering a black rectangle is
# worse than offering the still.
BROWSER_PLAYABLE_VIDEO_EXTS = {"mp4", "m4v", "webm", "mov"}

# Cosmetic file-type buckets for orphan files (report/render.py, "Attention
# required" table). An orphan is still not a 3D model file or an archive
# and is handled identically regardless of bucket - this only changes how
# it's *labeled* to the user. Motivated by real orphan files in stl_dl
# (image.png, jill poster.pdf, stw_980x500.webp, ...) that ARE a
# recognizable, common file type - showing "Unrecognized format" for a
# PNG reads as the tool being dumb, when really it just has nothing to do
# with a plain image file.
ORPHAN_TYPE_BUCKETS: dict[str, str] = {
    "png": "Image",
    "jpg": "Image",
    "jpeg": "Image",
    "gif": "Image",
    "bmp": "Image",
    "webp": "Image",
    "tif": "Image",
    "tiff": "Image",
    "svg": "Image",
    "ico": "Image",
    "heic": "Image",
    "pdf": "Document",
    "doc": "Document",
    "docx": "Document",
    "txt": "Document",
    "rtf": "Document",
    "odt": "Document",
    "md": "Document",
    "html": "Webpage",
    "htm": "Webpage",
    "mht": "Webpage",
    "mhtml": "Webpage",
    "url": "Webpage",
}
ORPHAN_DEFAULT_BUCKET = "Unrecognized item"

# Filler characters: what the naming rules count as a separator
# (naming/sanitize._SEPARATORS), and what rule 2 turns into spaces in
# destination folder names (naming rule 2 in naming/sanitize.py). "_" and
# "+" become a space, but a "_" between two digits a hyphen
# (sanitize.fillers_to_spaces). A hyphen is subtler: some real titles use it
# as a separator ("Warden - Elvis Parsley Portrait Bust"), and far more
# archives use it to join words ("rally-speedsters-kit-card-model"). So
# rule 2's hyphen switch (Smart hyphen adjustment, sanitize.smart_hyphens)
# turns a hyphen joining two words into a space, and keeps a spaced " - "
# and a hyphen between two digits.
FILLER_CHARS = ("_", "+", "-")

# Compression-expansion ratios measured on real archives - see
# architecture.md's "Free space guard" for what they are used for.
EXPANSION_RATIOS = {
    "zip": 1.52,
    "rar": 2.29,
    "7z": 2.68,
}

# Fallback ratio for an archive extension with no measured ratio.
DEFAULT_EXPANSION_RATIO = max(EXPANSION_RATIOS.values())

# Archive tool binaries (confirmed installed on the dev VM: 7zip package,
# unrar 7.20 non-free, unzip).
SEVEN_Z_BIN = "7z"
UNRAR_BIN = "unrar"
UNZIP_BIN = "unzip"

# Floor for a single archive-tool subprocess call. Not the whole budget
# for an extraction: execution/archive_tools.effective_timeout_seconds
# raises it for a unit whose expected output would need longer.
# Read-only listing calls, which produce no output at all, stay on this
# flat value.
EXTRACTION_TIMEOUT_SECONDS = 600

# The floor rate an extraction is assumed to sustain, used only to turn a
# unit's expected output size into a time budget.
#
# Deliberately about ten times BELOW what the real storage delivers, so
# it acts as a hung-process detector rather than as a performance
# prediction. Measured on an Unraid share, reading stl_dl and writing
# stl_tmp, clock stopped after sync:
#
#   Monster Madness Vol 3 (3 parts)  11.55 GB  114.1 s  101.2 MB/s
#   MiniMeadowsMayhem Dec 2025        7.47 GB   74.9 s   99.8 MB/s
#   Monster Madness Vol 4 (2 parts)   5.41 GB   54.4 s   99.4 MB/s
#   British Cold War Infantry         2.69 GB   23.6 s  114.0 MB/s
#
# At 10 MB/s the largest of those earns 1,155 s for work that really
# takes 114 s. That is the point: throughput here is a function of host
# state (those numbers were taken while the array was running a parity
# check after a power outage), so the budget scales with the work rather
# than betting on a rate.
MIN_EXTRACTION_BYTES_PER_SECOND = 10_000_000

# Safety cap on archive-inside-archive nesting depth, both for real
# recursive extraction (execution/nested_archives.py) and dry-run exact
# sizing (planning/freespace.py). Real data (a full stl_dl survey) never
# nests deeper than 1 level (25 packs, e.g. SV3D - Yola Sculpture.rar
# containing 4 inner .zip variants); this is generous headroom against a
# pathological/self-referential archive.
MAX_NESTED_ARCHIVE_DEPTH = 5

# Dry-run exact sizing for a nested archive entry (planning/freespace.py)
# is skipped - falling back to the whole unit's ratio-based guess - when
# the entry's own size exceeds this. Measured against real downloads: the
# 97 real nested-archive entries total 42.7 GB, but the handful over
# 300MB (28 of them) account for 36.4 GB of that - a real full dry run
# cost ~485s (up from ~0.35s) extracting all of it to scratch just to sum
# sizes. Capping at 300MB keeps 69 of 97 entries (71%) exact while
# cutting extracted bytes to ~6.3 GB, the deliberate trade of exactness
# for the rare huge nested case in exchange for dry run staying fast for
# the common one.
MAX_NESTED_ENTRY_EXACT_SIZE_BYTES = 300 * 1024 * 1024

# Manual-only categorization (architecture.md, "Categorization" - decided):
# what has no category lands in one fixed holding folder.
UNSORTED_CATEGORY_NAME = "_UNSORTED"

# A folder named so, and a date, is where a run of an old version put
# the orphan files, under stl_out/<category>/. None is made now, and one
# still in a library is never taken for a pack: execution/reconcile.py
# skips it, and no name typed may begin so.
ORPHANED_FOLDER_PREFIX = "_orphaned_"

# Resin-printing signal (architecture.md, "Print technology, printed
# status, marks"): a pack
# containing one of RESIN_PROJECT_EXTS (defined at the top of this file,
# since MODEL_EXTS is built from it), or any filename containing
# RESIN_NAME_SIGNAL case-insensitively, is auto-detected as
# print_technology='resin' when it is recorded.
RESIN_NAME_SIGNAL = "supported"

# Thumbnailing (architecture.md, "Where the pictures are" - decided).
THUMBNAIL_SIZE_PX = 256
PREVIEW_SIZE_PX = 1024

#: The 3D viewer's two limits, in bytes of binary-STL mesh. Above the first,
#: the viewer says a model will take a while to load before anything is
#: fetched; above the second it refuses and offers the download. Fixed
#: numbers rather than derived from this machine's memory like the render
#: ceiling, because what they protect is the reader's browser tab. 250 MB
#: admits 99.6% of the loadable models of a library of 900,000 files.
DEFAULT_VIEWER_LARGE_MODEL_BYTES = 100_000_000
#: Decimating an over-limit model to fit is not worth it - the cheap
#: method looks like melted wax and the good one costs 111 s and 6.4 GB
#: for a 423 MB model - so a big model is loaded in FULL, slowly, rather
#: than reduced to garbage. 1 GB of mesh is about 2-2.5 GB of peak browser
#: memory: fine on a desktop, refused above so a tab is not asked for more
#: than it can hold. Env-tunable per install.
DEFAULT_VIEWER_MAX_MODEL_BYTES = 1_000_000_000
#: How much converted mesh the viewer keeps on disk (webui/mesh_cache.py)
#: before evicting the least recently viewed. 2 GiB holds a few hundred
#: typical meshes; 0 turns the cap off. Bytes of binary STL, on the
#: appdata volume, not memory - it protects disk, not the browser tab.
DEFAULT_VIEWER_CACHE_BYTES = 2_147_483_648
# Full-size preview folder, created next to STLs in stl_out -
# underscore-prefixed convention matching "_review"/"_UNSORTED".
#
# Usually this tool's, and NOT ALWAYS: an archive can carry one in, and
# intake keeps it. Which files in one came out of the archive is
# recorded at intake, in `pack_original_images`, because that is the
# only moment it is knowable - see architecture.md, "Where the pictures
# are". Anything reading or writing this folder has to decide which it
# is dealing with.
IMG_FOLDER_NAME = "_img_"

# Two stores, two formats - see rendering/encode.py for the measurements
# and for why the difference is not stylistic. Quality 85 for both,
# which is where the ratios above were measured and where neither is
# distinguishable from the PNG it replaces at these sizes.
THUMBNAIL_QUALITY = 85
PREVIEW_QUALITY = 85
#: Every suffix a preview may be found under, newest first; the first is
#: what one is written as. The extension is part of the decision, not a
#: detail: the file exists so other software opens it. PNGs written
#: before the format changed are left exactly where they are - the
#: gigabytes of an older library are not worth a conversion pass - so
#: the reader tries both.
PREVIEW_SUFFIXES = (".jpg", ".png")
#: The neutral the WebUI puts behind every thumbnail and preview in its
#: light theme (`--well` in style.css:.pack-thumb,.hover-preview
#: img,.detail-preview img and the cover picker's candidates). A JPEG has
#: no alpha, so what it is flattened onto has to be what the transparent
#: WebP beside it shows through to - otherwise the hover panel changes
#: tone the moment the large version replaces the small one. The dark
#: theme's wells are dark, and a preview there shows its own light gray,
#: because the JPEG is what other programs open from the share.
PREVIEW_BACKGROUND = (238, 238, 238)

# 3MF embedded-thumbnail extraction (architecture.md, "Other formats" -
# decided). The official OPC package-relationship type for a thumbnail, per
# the 3MF/OPC spec - confirmed present verbatim in every real 3MF file
# sampled from real downloads.
THREEMF_THUMBNAIL_RELATIONSHIP_TYPE = "http://schemas.openxmlformats.org/package/2006/relationships/metadata/thumbnail"
