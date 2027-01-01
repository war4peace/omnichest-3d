# Libraries

*Admins only.* A library is a folder with categories in it, and packs in the
categories. The tool reads the folder where it is: adding a library moves and
copies nothing. You can have as many libraries as you like, and browse them
together.

**Admin / Libraries** has a tab for each library.

## Add a library

1. Give the container access to the library folder: see
   [Installing](installing.md#change-a-folder-later).
2. On **Admin / Libraries**, open **Add a library**.
3. Type the path, such as `/libraries/miniatures`, or press **Browse…**.
4. Press **Check**. The page says how many categories and packs it found, and
   warns you if the folder does not look like a library.
5. Read **What will happen**, then press **Add library**.

The tool reads every file, so a large library may take a long time. You can close
the page. Until the library is ready, viewers do not see it. Prepare and Run are
disabled until the files are read.

**What will happen** follows the choices under **New libraries** on **Admin /
Settings**. Two other buttons give you more control:

- **With the wizard…** lets you change the choices for this library only.
- **Step by step…** stops after each step and waits for you. Choose this way to
  review what the tool found, and the new names of the packs, before going on.

The tool cannot change the files of a library on a read-only share. Everything
else works, such as browsing, downloading, tags and favorites.

## What the tab shows

![The tab of a library that is ready: what waits for you, and the library's figures](pictures/libraries-tab.webp)

- **What waits for you** lists what the checks found, such as junk or identical
  packs. Nothing is changed until you decide: see [Cleaning up a
  library](cleaning-up.md).
- **Statistics** opens charts of the library's size, growth, types of models and
  repeated files.
- **Thumbnails** shows how many models are drawn, and how long the rest will
  take. **Pause thumbnails** and **Start thumbnails** act on this library only.
- **Rename packs…** tidies the names of the packs: see [Organizing
  packs](organizing.md).

## Monitoring

A monitored library notices the changes you make in a file manager. A pack that
you move or rename within the library is updated after a few seconds. A pack that
you add, change or delete is updated about a minute after the last change, so that
a pack still being copied is not read too early. To update a changed pack sooner,
press **Read again** on the pack's page.

The icon at the top of the tab shows whether the library is monitored. Rest the
pointer on the icon to read more.

**Library settings…** on the tab toggles monitoring, and sets when the tool
compares the whole library with its records (**Full look**) and repeats the
**Clean-up checks**.

### A library on another machine

A library can be stored on another machine than the one that runs Docker, such as
a NAS. Mount the NAS's share on the machine that runs Docker, then give the
container access to the mounted folder.

The tool cannot monitor such a library, because a network share does not report
the changes made on it. Press **Refresh library** after you change the library,
or wait for the next **Full look**.

A library stored on the machine that runs Docker is monitored, even if you change
its files from another computer over the network.

## Refresh a library

**Refresh library** compares the whole folder with the tool's records:

- A new pack is added.
- A pack that was changed is read again.
- A pack that was moved or renamed keeps its tags, marks, cover and thumbnails.
  [How the tool recognizes a moved pack](#how-the-tool-recognizes-a-moved-pack)
  is described below.
- A pack that is missing is listed, but not forgotten.

A refresh never deletes anything, in the library or in the records.

### How the tool recognizes a moved pack

A pack that stays in its folder is never listed as a new pack, no matter how much
of the pack changes.

To move packs to another library, use **Move to library…**: see [Move packs to another
library](organizing.md#move-packs-to-another-library).

A pack that was moved or renamed outside the tool is recognized by its model files:

| Where the pack is now | What must be the same |
|---|---|
| In the same library | At least 80% of the model files, by name and size |
| In another library | All model files: their names, their sizes and their folders inside the pack |

The 80% are counted in the version of the pack that has more model files. Two
examples:

| What changed when the pack was moved | Result |
|---|---|
| A pack of ten models got two more | 10 of 12 model files are the same, which is 83%. The pack is recognized. |
| A pack of four models lost one | 3 of 4 model files are the same, which is 75%. The pack is not recognized. |

If a moved pack is not recognized, the tool adds the folder as a new pack, without
the tags and marks. The old pack is listed as [missing](#packs-that-are-missing) and
keeps its tags and marks until an admin forgets the old pack.

If several missing packs have the same model files, the tool compares the names of
their folders. If the names don't show which pack was moved, the tool adds a new
pack.

## Packs that are missing

When the folder of a pack has disappeared, viewers no longer see the pack, and
admins see it marked *folder missing*. The tab says how many packs are missing.

Press **See which, and forget them** for the list. If you deleted the packs on
purpose, press **Forget all … packs…**, or **Forget these … packs…** for one
category. The pop-up shows which tags, marks and prints go with them. If a pack
should still be there, put its folder back, and the next reading finds the pack
again.

If a whole library is missing, for example because a disk is not connected, its
packs are not listed. The tab says since when the library is missing, and the
library continues when the folder is back.

## Change or remove a library

**Library settings…** has these too:

- **Name**: what the pages call the library.
- **Network address**: the library's share as your computers open it, such as
  `smb://server/models`. The [helper](slicer.md) needs this address.
- **Set aside**: takes the library out of use and hides its packs from viewers.
  Everything you did in the library is kept, and the library can be brought back.
  If its folder has moved, type the new path first. The tool refuses a folder that
  holds no pack of the library.

**Forget this library…** removes the library from the tool's records: its packs,
tags, marks and thumbnails. The files stay where they are. If you add the
library again, it is read from the start.

## The default library

A new pack goes to the library that already has its category. If no library has
the category, or several do, the pack goes to the **Default library**, which you
choose on **Admin / Settings**. The default library is also used if the only
library that has the category is read-only or unavailable. You can choose another
library for each pack in **Prepare**.

---

Next page: [Finding packs](finding-packs.md)
