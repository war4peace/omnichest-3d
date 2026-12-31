# Change list

This page lists what changes for users in each version of OmniChest 3D, newest first.
The [roadmap](docs/roadmap.md) lists the planned features.

## 0.2.2 (2026-12-31)

- **Packs can move to another library.** If you have two or more libraries, press
  **Move to library…** for selected packs, on a pack's page, or for whole categories on
  the **Categories** page. The packs keep their tags, marks, covers, thumbnails and
  prints. The tool moves the packs in the background, and you can pause, resume or stop
  the move. [The manual](docs/manual/organizing.md#move-packs-to-another-library)
  explains each step.
- **Help in the web interface.** The **?** at the right of the top bar opens
  [the manual](docs/manual/README.md) in a new tab, at the page that explains the part
  of the tool you are using. A search box finds the sections that hold your words. Help
  needs no internet access, and is available before signing in too.
- **The helper's menu opens the manual.** **Open the manual** is a new entry in the
  menu of the helpers for Windows, Linux and Mac. After the update, the tool offers
  the new helper, version 0.2.2, for each computer. Updating the helper is optional.
- **The Computers page has the same name everywhere.** The title of the page and the
  helper's menu said *My computers*.
- **Sliced files can be downloaded.** The page of a print has a **Download** button, for
  example to print the file again. The list on the **Prints** page has a download icon for
  each print. Until now, the only way to the file was the helper's **Open folder**.
- **The page of a pack shows the pack's documents.** If a pack holds PDF, text or
  Markdown files, such as instructions or a license, the page has a **Documents** tab
  beside the **Models** tab. A PDF opens in a new browser tab, and a text opens in a
  pop-up. Every document can be downloaded.
- **Viewers no longer see the sliced files of hidden packs.** The **Prints** page listed
  these files for every account, with the name of the pack's folder.
- **Two additions to the manual.** [Every naming rule](docs/manual/organizing.md#the-naming-rules)
  is explained with an example, and
  [a new section](docs/manual/libraries.md#how-the-tool-recognizes-a-moved-pack) tells
  how the tool recognizes a pack that was moved outside the tool.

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
