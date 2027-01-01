# A pack's page

Click a pack's name or thumbnail to open its page. The page shows the cover and
the tags at the top, and the models below. If the pack holds documents, such as
instructions, the page has a tab for the documents. If the pack holds sliced files,
the page has a tab for the sliced files.

![The page of a pack, with its cover, its tags and its models](pictures/pack-page.webp)

## Look at a model

- Press a **thumbnail** to display its large image.
- Press **3D** to turn the model in your browser. Drag to turn, and scroll to
  zoom.

The 3D view opens 26 model formats, such as STL, 3MF, OBJ, FBX, STEP, Blender and
CHITUBOX. The page [Model formats](model-formats.md) lists every format, and what
the tool shows of each. A model that is too large for the 3D view can still be
downloaded.

*Admins only.* If a model lies on its side, press **Turn X**, **Turn Y** or
**Turn Z** until it stands, then press **Save**. The thumbnail is drawn again, for
everyone. The file does not change.

If the pack has many files, type a part of a file or folder name in **Filter this
pack's files**.

## Download

- **Download** beside a model saves the file.
- **Download all (.zip)** saves the whole pack, and **Download folder (.zip)**
  one of its folders.
- Check up to 200 models and press **Download selected (.zip)** to save just
  those.

With the helper on your computer, you can also open a model in your slicer from
this page: see [Opening models in your slicer](slicer.md).

## Read the documents

If the pack holds PDF, text or Markdown files, the page has a **Documents** tab
beside the **Models** tab. The number on each tab says how many files the tab
lists.

| Document | What a click on the document's name does |
|---|---|
| `.pdf` | Opens the document in a new browser tab |
| `.txt`, `.md` | Shows the text in a pop-up |

A PDF opens in a tab of its own so that the browser's PDF viewer has the whole
window. Every common browser has a PDF viewer, with search, zoom and printing.

A Markdown (`.md`) file is shown with its formatting, and with its pictures if the
pictures are in the pack. A picture on the internet is shown as a link, because the
tool does not load pictures from the internet.

![The Documents tab of a pack, with two PDFs and two text files](pictures/pack-page-documents.webp)

- **Open** beside a document opens the document in a program on your computer. **Open**
  needs the [helper](slicer.md#open-a-document).
- **Download** beside a document saves the file.
- Check up to 200 documents and press **Download selected (.zip)** to save just
  those.
- **Filter this pack's files** looks for the names of files and folders, on every
  tab. The text inside the documents is not searched.

## Open or download the sliced files

If the pack holds files that are already sliced for a printer, such as `.gcode` or
`.ctb` files, the page has a **Sliced files** tab. The tab shows the name, the folder
and the size of each sliced file.

![The Sliced files tab of a pack, with the Open menu of a sliced file](pictures/pack-page-sliced.webp)

- **Open…** beside a sliced file opens the file in a program on your computer, such as
  *PrusaSlicer G-code Viewer*. **Open…** needs the
  [helper](slicer.md#open-a-sliced-file).
- **Download** beside a sliced file saves the file.
- Check up to 200 sliced files and press **Download selected (.zip)** to save just
  those.

A `.gcode.3mf` file from Bambu Studio or OrcaSlicer is a sliced file too. The file holds
G-code and no model, so the file is not on the **Models** tab.

## Mark what you printed

Press **Edit** in the **Printed** column to record whether a print of the model
was successful or failed, and on which printer. **Edit** also sets the
technology: resin, FDM or both. Everyone sees these marks.

**☆** marks a model as your favorite, and **+ Wishlist** puts it on the shared
wishlist.

## Tags

Type a tag in **Add tags**, then press Enter, click outside the box or press
**Add**. To add several tags at once, type a comma between them.

- **×** hides the tag from your own pages.
- *Admins only.* **⌫** removes the tag from the pack, for everyone.

## Choose a cover

*Admins only.* The tool uses a picture from the pack's folder as the cover, or the
picture of a model if the folder has none. To choose another, press **Choose
cover**, then **Use this** under the picture you want.

If you have just put a picture or a model into the pack's folder, press **Read
again** first.

## Colors

*For slicer projects: a `.3mf` file saved by Bambu Studio, OrcaSlicer,
PrusaSlicer and similar programs.*

A project that prints in two or more colors shows a square for each color beside
its name, and opens in its colors in the 3D view.

A STEP file with two or more colors opens in its colors too. You can try other colors
on the STEP file in the 3D view, but you cannot save the colors as a template.

### Try other colors

![The 3D view of a project in two colors, with the box to pick another color](pictures/pack-page-colors.webp)

1. Press **3D**, then a color's square above the model.
2. Pick a color on the wheel, type its code, or choose one of your filaments.
   The filaments closest to the color come first.
3. To keep the colors, type a name and press **Save as template**. Everyone can
   use the template.

A translucent filament is drawn see-through. The **Opacity** slider changes how
much shows through.

### Find the filaments for a print

*This needs Spoolman: see [Filaments](filaments.md).*

Press the color squares beside the file's name. For each color of the print, the
pop-up shows:

- **The same color**: filaments you have in stock that look the same.
- **Close**: the nearest filaments in stock, if none looks the same.
- **Your pick**: a list of the filaments you have spools of. The recommended
  filaments come first, then the others, nearest color first. A ⚠ marks each
  filament that the tool does not recommend, but you can pick any filament.

To see why the tool does not recommend a filament, pick the filament, then rest
the pointer on the ⚠ beside the list. The usual reasons are:

- The color is not close to the color in the file.
- The material may not bond well with the other filaments of the same object.
- All spools of the filament are empty.

Colors that meet on one object are matched in one material, because different
materials may not bond well together. You can change the material above the list.

**Save as template** keeps your picks. Under **Color templates** you can use a
template again, and check **Printed** when you have printed with it.

## Rename or delete the pack

*Admins only.* **Rename** and **Change…** (the category) are described in
[Organizing packs](organizing.md).

**Delete pack** deletes the pack's folder from the disk. The pop-up shows what
goes with it. **A deleted pack cannot be restored.** To delete single files,
check them and press **Delete…**.

---

Next page: [Model formats](model-formats.md)
