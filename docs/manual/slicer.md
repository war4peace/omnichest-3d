# Opening models in your slicer

The **OmniChest 3D helper** is a small program for Windows, Linux and Mac. With
the helper on your computer, you open a model from the web interface in your slicer
with one click. The helper tells the slicer where the file is on the share, so you
do not have to download the file yourself.

The helper is optional. **Download** works on any computer.

## What you need

- The library is on a network share, and your computer can open that share.
- The tool can tell your computer apart from others by its address, or you choose
  the computer yourself (see [below](#if-the-wrong-computer-answers)).

## Install the helper

1. In the menu (☰), open **Computers**, choose your system, and download the
   helper.
2. Run the file. The helper installs itself for your account and needs no
   administrator rights.
   - **Windows** may say "Windows protected your PC", because the helper is not
     signed. Choose **More info**, then **Run anyway**.
   - **Linux**: mark the file as a program first. Follow the instructions on the
     **Computers** page, **Linux** tab.
   - **Mac**: the helper needs a Mac with Apple's own chip, and macOS 13 or later.
     Follow the instructions on the **Computers** page, **Mac** tab.
3. The helper asks for the server's address. Copy the address from the page.
4. The helper shows a code. Type the code under **Pair a computer** and press
   **Continue**.
5. Check that the page names your computer, and press **Pair as a new computer**.
6. The helper looks for the folder of each library on your computer. Confirm each
   folder.

A code is valid for ten minutes. If the code has run out, start pairing again in
the helper.

## Open a model

![The Open menu of a model, with the slicers on this computer](pictures/slicer-open.webp)

- On a pack's page, press **Open…** beside a model, then a slicer. The menu lists
  the slicers on your computer that can read the file.
- To open up to 10 models at once, check them and press **Open…** above the list.
- **Its folder** shows the file in your file manager. **Open folder** at the top
  of the page shows the pack's folder.

> The slicer opens the library's own file. To keep that file unchanged, save your
> project under another name or in another folder.

The slicer opens the file as it is stored. If you turned the model in the 3D
view, use **Download upright** on the model's own page to get a turned copy.

## Open a sliced file

The helper also opens files that are already sliced for a printer. **Open…** is beside
each file on the **Sliced files** tab of a
[pack](pack-page.md#open-or-download-the-sliced-files), and on the page of a
[print](prints.md). The menu lists the programs on your computer that can show the file:

| Program | Sliced files it opens |
|---|---|
| PrusaSlicer G-code Viewer | `.gcode`, `.gco`, `.g`, `.bgcode` |
| SuperSlicer G-code Viewer | `.gcode`, `.gco`, `.g` |
| UltiMaker Cura | `.gcode`, `.g`, `.ufp` |
| OrcaSlicer | `.gcode`, and a `.gcode.3mf` file that OrcaSlicer saved |
| Bambu Studio | `.gcode`, `.gcode.3mf` |
| Creality Print | `.gcode` |
| CHITUBOX | `.ctb`, `.cbddlp`, `.phz`, `.pwmx`, `.pwmo`, `.pwma` |
| UVtools | The formats of resin printers, such as `.ctb`, `.photon`, `.pwmx`, `.sl1` and `.goo` |

The two G-code viewers are parts of PrusaSlicer and SuperSlicer, so you do not have to
install a viewer yourself.

If your program is not in the table, choose **Add a slicer…** in the helper's menu, and
check the formats that the program opens.

> **UVtools can change a sliced file by opening the file.** UVtools rewrites some older
> `.photon`, `.cbddlp`, `.phz` and `.ctb` files while opening them, and does not ask first.
> **Open…** opens the library's own file, so UVtools then changes the file in the library.
> To keep the library's file unchanged, press **Download** and open the downloaded file in
> UVtools.

UVtools may ask whether to change the version of a file. The answer does not change the file.
The version in the file changes only if you save in UVtools.

## Open a document

The helper also opens the documents of a pack. **Open** is beside each document on the
**Documents** tab of a [pack](pack-page.md#read-the-documents). The document opens in the
program that your computer uses for such files, for example your PDF reader.

> The program opens the library's own document. If you change the document and save it under
> the same name, the document in the library changes, for everyone. To keep the library's
> document unchanged, save your version under another name, or press **Download** and change
> the downloaded document.

The helper opens only `.pdf`, `.txt` and `.md` files this way, and refuses every other file.
If your computer has no program for a document, Windows asks you to choose a program. On
Linux and Mac, the web interface says that no program opened the file.

> Some PDF viewers might warn against the local helper as not having a valid signature.

## The helper's menu

Click the helper's icon in the notification area, the panel or the menu bar. The
menu shows:

- the [printers](printers.md) added to the tool, and what each printer with live
  status is doing;
- the tasks the server is running;
- the slicers it found. You can switch a slicer off, or add another;
- the path to each library, which you can change.

**Open OmniChest 3D** opens the pack list in your browser. **Open the manual** opens
this manual, even if the helper is not paired yet.

When a new helper version is available, the menu and the top bar of the web
interface tell you.

## If the wrong computer answers

The tool opens a model on the computer whose helper has the same address as your
browser. If several computers share an address, for example behind a proxy, open
**Computers** and choose yours under **This browser**.

On a device without the helper, choose **No computer**, and the **Open…**
buttons go away.

## Remove the helper

On Windows, remove the helper in **Settings / Apps**. On Linux and Mac, choose
**Remove from this computer** in its menu. The computer is then no longer paired.

If you no longer have the computer, press **Revoke** beside it on **Computers**.

---

Next page: [Prints](prints.md)
