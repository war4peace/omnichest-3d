# Prints

The **Prints** page lists your sliced files: what each one prints, for how long
and with which material. The page shows what you have sliced. What your
printers have really printed is on the page of each [printer](printers.md).

![The Prints page: the picture, the printer, the time and the material of each sliced file](pictures/prints.webp)

## Say where your sliced files are

If you save sliced files in the packs, there is nothing to set. The tool looks
through your libraries.

If you save your sliced files in a folder of their own:

1. Give the container access to the folder, as `/prints/sliced` for example: see
   [Installing](installing.md).
2. On **Admin / Settings**, under **Printers**, add the folder to **Print
   folders**.

The tool then reads only the folders you added.

If a print folder has another path now, type the new path in **New path**, below the
folder on **Admin / Settings**, and press **Use this path**. The prints keep their links
and history. **New path** is shown only if the print folder is not at its old path, or is
empty.

## Read the files

*Admins only.* Press **Scan for prints**. Later, press **Refresh print archive** to
read new files. The tool reads these files and never changes them:

| File | From |
|---|---|
| `.gcode` | PrusaSlicer, OrcaSlicer, Cura and other slicers for filament |
| `.gcode.3mf` | Bambu Studio |
| `.pwmx` | Anycubic resin printers |

A run also reads the sliced files in the packs it brings into a library.

## Find a print

Search for a file or for a model that was on the plate. The boxes filter by
technology, material and printer, and a click on a heading sorts the list.

Press a print to open its page. The page shows the plate, the time, the material,
every setting of the slicer, and each time a printer ran the file.

**Open…** on the page of a print opens the sliced file in a program on your computer,
such as *PrusaSlicer G-code Viewer*. **Open…** needs the
[helper](slicer.md#open-a-sliced-file).

**Download** saves the sliced file to your computer, for example to print the file
again. In the list, the arrow beside the picture of a print does the same. The tool
cannot send the file to a printer.

## Match a print to its model

The tool looks up each model on the plate in your libraries. A sliced file in a
pack belongs to that pack. Otherwise, the name of the model decides.

If several packs have a model of that name, the print shows a **?**. Open the
print and choose the right pack, or choose **none of these**. The tool keeps your
choice.

A resin file does not name its models, so the tool can match it only by the pack
it is in.

On a pack's page, a model you have sliced shows *printed 3×*. Whether the print
came out well is for you to say, under **Printed**.

---

Next page: [Printers](printers.md)
