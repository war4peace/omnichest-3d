# Change list

This page lists what changes for users in each version of OmniChest 3D, newest first.
The [roadmap](docs/roadmap.md) lists the planned features.

## 0.2.3 (2027-01-01)

- **Sliced files from Bambu Studio are no longer counted as models.** A `.gcode.3mf` file
  holds G-code and no model, so the 3D view could not show the file. Such a file is now on
  the new **Sliced files** tab, and no longer on the **Models** tab. The update deletes the
  thumbnail of the file, and the marks **Printed**, **Favorite** and **Wishlist**. The file
  does not change.
- **A new installation can start from a backup.** The first page offers **Restore a
  backup** beside **Create an admin account**. The backup can be in the backup folder, in
  the external folder or on your computer. Until now, you had to create an admin account
  before you could restore a backup.
  [The manual](docs/manual/backups.md#restore-a-backup-on-a-new-installation) explains the
  steps.
- **After a restore, a page lists what is left to do.** If a library or a print folder is at
  another path, or a printer needs its API key again, the page **After the restore** opens
  when an admin signs in. The tool looks for the new paths and fills in those it finds. A
  library without its new path is set aside, and can be brought back later.
  [The manual](docs/manual/backups.md#after-the-restore) explains the page.
- **The page of a pack shows the pack's sliced files.** If a pack holds files that are
  already sliced for a printer, such as `.gcode` or `.ctb` files, the page has a **Sliced
  files** tab. The tab has **Download** beside each file, and a ZIP of the files you select.
  [The manual](docs/manual/pack-page.md#open-or-download-the-sliced-files) explains the tab.
- **The helper opens sliced files.** **Open…** is beside each file on the **Sliced files**
  tab, and on the page of a print. The file opens in PrusaSlicer G-code Viewer, SuperSlicer
  G-code Viewer, UltiMaker Cura, OrcaSlicer, Bambu Studio, Creality Print, CHITUBOX or
  UVtools, depending on the format of the file. Opening sliced files needs version 0.2.3 of
  the helper, which the **Computers** page offers after the update. An older helper opens
  models as before.
  [The manual](docs/manual/slicer.md#open-a-sliced-file) shows which program opens which
  format.
- **UVtools can change a sliced file by opening the file.** UVtools rewrites some older
  `.photon`, `.cbddlp`, `.phz` and `.ctb` files while opening them, and **Open…** opens the
  library's own file. [The manual](docs/manual/slicer.md#open-a-sliced-file) says how to keep
  the library's file unchanged.
- **The helper opens documents.** **Open** is beside each `.pdf`, `.txt` and `.md` file on the
  **Documents** tab of a pack. The document opens in the program that your computer uses for
  such files. The program opens the library's own document, so what you save under the same
  name changes the document in the library. Opening documents needs version 0.2.3 of the
  helper. [The manual](docs/manual/slicer.md#open-a-document) explains the button.
- **The search finds packs by any of their files.** A word in the search box now also finds
  packs by the names of the documents, sliced files, pictures and other files in a pack.
  Until now, the search looked at the names of packs, categories, tags and model files. A
  word can now find more packs than before. Words of one or two letters now find files too.
  Two new keys narrow the search: `file:assembly` finds the packs with a file that has
  *assembly* in its name, and `ext:ctb` finds the packs with a `.ctb` file.
  [The manual](docs/manual/finding-packs.md#search) lists all keys.
- **The helper opens more model formats.** UltiMaker Cura also opens `.amf`, `.ply`, `.glb`,
  `.gltf` and `.x3d` models, Lychee Slicer opens `.glb` and `.lyt`, and CHITUBOX opens
  `.glb` and `.gltf`. The helper for Mac now finds CHITUBOX too. The new formats need
  version 0.2.3 of the helper.
- **A print folder can get a new path.** If a print folder is not at its old path, type the
  new path on **Admin / Settings** and press **Use this path**. The prints keep their links
  and history. Until now, you had to remove the folder and add the folder again, and the
  links to models that you had made by hand were lost.
- **A wrong folder is refused for a library.** **Use this path** on the **Libraries** page
  now refuses a folder that holds no pack of the library. Until now, the next refresh marked
  every pack of the library as missing.
- **The tool says when every library is set aside.** Until now, the **Import** and
  **Libraries** pages said that there was no library.
- **Resume warning delay fixed.** If adding a library stopped and you pressed **Resume**, the
  warning could stay for up to a minute.
- **The faster way to get the thumbnails back lasts until the end.** If the server restarted
  while the large pictures were being shrunk after a restore, the tool drew all other models,
  which takes much longer. Now the tool goes on shrinking.
- **A restore explains how the thumbnails come back.** If a backup has no pictures, the
  page now says what sets the two choices apart: shrinking the large pictures is much
  faster than drawing the models again, with no visible loss of quality.
- **A damaged `.zip` archive no longer costs its pack a good file.** If one file in a
  `.zip` archive was damaged, the tool could also delete the last file it unpacked,
  although that file was good. Now the tool deletes only the damaged file. If a pack is
  marked *partial*, its page lists the missing files under *Missing from the archive*. To
  get a missing file back, download the archive again.
- **The tool names the links to models that you are about to lose.** If you linked a print to
  a model by hand and then remove the print folder, the link is deleted with the print.
  Until now, the question before **Remove** did not say so. The clean-up step **Identical
  packs** also keeps a pack if a print in the pack has such a link and the other pack has
  the same print.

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
