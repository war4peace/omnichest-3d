# Change list

This page lists what changes for users in each version of OmniChest 3D, newest first.
The [roadmap](docs/roadmap.md) lists the planned features.

## 0.2.1 (2026-12-30)

- **STEP and IGES files are now better supported.** The tool draws the thumbnails of
  `.step`, `.stp`, `.igs` and `.iges` files, and opens these files in the 3D view. A
  STEP file is shown in the colors of its parts. After the update, the tool draws the
  thumbnails of the STEP and IGES files that your libraries already hold. If you paused
  the thumbnails of a library, press **Start thumbnails** on the library's tab.
- **Greatly optimized the process of opening large `.3mf` files in the 3D viewer.** A
  slicer project with 18 million triangles took a minute to prepare on a test server,
  and now takes 4 seconds. The thumbnails of `.3mf` files and the check for corrupted
  files are faster too.
- **3D view zoom fixes and placement enhancements.** The 3D view no longer cuts a model
  off when you zoom in, and no longer hides the model when you zoom out. The grid now
  lies at the bottom of the model. The grid was often drawn too low.

## 0.2.0 (2026-12-29)

This is the first public version. The [README](README.md#what-it-does) lists what the
tool does, and [the manual](docs/manual/README.md) explains how to use the tool.

The helpers for Windows, Linux and Mac have the version 0.2.0 too.
