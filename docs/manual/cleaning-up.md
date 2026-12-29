# Cleaning up a library

*Admins only.* A library that has grown for years holds junk, duplicates and files
with wrong names. The tool looks for them and lists what it finds, and you decide
what is changed.

> **Files that a clean-up deletes cannot be restored.** Read the list of a step
> before you press its button.

## The steps

On the library's tab under **Admin / Libraries**, **What waits for you** says what
each check found. Press **Review…** to open the step.

![A step of the clean-up: two packs that hold the same files, with a picture of each](pictures/cleaning-up-pairs.webp)

| Step | What it finds | What its button does |
|---|---|---|
| **Archives** | Archives inside packs | Extracts the contents of an archive that holds files the library does not have, then deletes the archive. Deletes an archive whose files the library already has. Can delete a pack that holds a damaged archive: see [Archives inside packs](#archives-inside-packs) |
| **Extensions and dates** | Files without an extension or with a wrong one, and files dated in the future | Corrects the names and the dates |
| **Junk** | Files nobody needs, and packs without a model | Deletes them |
| **Mac leftovers** | Files a Mac adds beside the files it copies | Deletes them |
| **Redundant path length** | Folders that hold a single subfolder | Moves the content of the subfolder up, and removes the subfolder |
| **Copies inside a pack** | Folders a pack holds twice | Deletes the second copy |
| **Packs another pack holds** | Packs and folders that another pack holds too | Deletes one of the two |
| **Names Windows cannot open** | Files and folders with a name Windows does not accept | Renames them, for example `:` becomes `-` |

Take the steps in this order, to avoid redundant checks or missed findings.
**Skip this step** goes on to the next.

**Refresh** on a step checks the library again. Without a refresh, the step shows
what the last check found, and when that was.

## Archives inside packs

The **Archives** step extracts an archive into a folder in its pack. The folder has
the same name as the archive: `Dragon_Vase-v2.zip` becomes the folder
`Dragon_Vase-v2`. If that name is taken, the tool adds the type of the archive, as
in `Dragon_Vase-v2 (zip)`.

The [naming rules](organizing.md#tidy-many-names-at-once) do not change the name of
this folder. The rules tidy only the names of packs, not of the folders and files
inside a pack.

- An archive with a password and a multi-volume archive are not touched.
- If an archive is damaged, the step deletes its whole pack, but only if the rest
  of the pack is pictures, documents, videos, programs or junk. Otherwise the
  archive and the pack stay.

## Choose what counts as junk

The **Junk** step has a check box for each kind: leftovers of Windows, of a Mac
and of other programs, unfinished downloads, backups of Blender files, web
shortcuts, materials that no model uses, and empty folders. Uncheck a kind to
keep it.

For **packs holding no model**, choose what happens:

- **Delete them** deletes packs that hold only pictures, documents, videos and
  junk.
- **List them** shows these packs, and you decide for each.
- **Keep them** leaves these packs out of the list.

A run uses the same choices for the packs it brings into the library.

## Decide between two packs

**Packs another pack holds** has three tabs: identical packs, packs inside a
bigger one, and folders another pack holds. Each pair shows a picture of both
sides, and the tool proposes which side goes.

- To delete the other side instead, select it.
- To keep both, select **Both stay**.

The tool remembers your choice. The pack that stays gets the tags and marks of
the pack that goes. Before the tool deletes a file, it reads both sides again to
make sure that they still match.

## Damaged files

A model file that is empty, cut short or unreadable is marked *corrupted*, and so
is its pack. Type `corrupted:yes` in the search box to see these packs.

The tool does not repair or delete damaged files. Download the pack again, or
delete the file on the pack's page.

## Let the tool clean up by itself

Under **New libraries**, **Admin / Settings** has a check box for each step.
The tool takes the checked steps by itself when you add a library. If a step
would delete more than a quarter of the library, the step deletes nothing and
asks you first.

To repeat the checks at night, open **Library settings…** on the library's tab
and set **Clean-up checks**. A repeated check lists what it finds, and changes
nothing.

---

Next page: [Opening models in your slicer](slicer.md)
