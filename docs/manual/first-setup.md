# The first setup

When accessed for the first time, via its web interface, the tool opens a wizard, **Set up OmniChest 3D**. The wizard
creates your account, asks a few questions and adds your first library.

If you leave every answer as it is, the tool renames nothing and deletes
nothing.

If you have a backup of another installation, choose **Restore a backup** at the top of
the first page. The accounts and settings then come from the backup, and the steps below
are not needed. [Backups](backups.md#restore-a-backup-on-a-new-installation) explains the
restore.

## The steps

Press **Next** after each step.

1. **Admin account**: your name and a password of at least 8 characters. An
   admin may change everything in the tool.
2. **Theme**: light, dark, or the same as your computer.
3. **Other user accounts**: an account for each person who will use the tool. You
   can add accounts later: see [Accounts](accounts.md).
4. **Folders**: whether the folders you chose while [installing](installing.md)
   are ready. If a folder is not ready, the page says why. Resolve the issue,
   then press **Check again**.
5. **Covers and thumbnails**: whether the tool draws a picture of every model in
   a new library. Fully processing a large library can take days. The library
   can be used while this step is being processed.
6. **Naming rules**: whether the tool tidies the names of the packs in a new
   library, and by which rules.
7. **Clean-up**: what the tool may clean up by itself in a new library.
8. **Monitoring**: whether the tool notices packs that you add, move or delete
   outside the tool.
9. **Backups**: when the tool backs up its database, and how many backups it
   keeps.
10. **First library**: the folder that holds your models.

> **Most clean-up steps delete files, and deleted files cannot be restored.**
> Leave the steps unchecked if you are not sure. The tool then lists what could be
> cleaned up, and you decide later.

## Add your first library

![The last step of the wizard: the folder was checked and holds 5 categories and 12 packs](pictures/first-setup-library.webp)

A library is a folder with categories in it, and packs in the categories:

```
Models/
    Vases/
        Spiral Vase/
            vase.stl
            photo.jpg
    Toys/
        Tug Boat/
            boat.stl
```

1. Type the folder's path as the container sees it, such as
   `/libraries/models`, or find the folder with **Browse…**.
2. Press **Check**. The page says how many categories and packs the folder
   holds. Nothing in the folder is changed.
3. Read **What will happen**, then press **Add library**.

You can close the page now. The tool reads the folder, chooses a cover for each
pack and draws the thumbnails. When the library is ready, the task list in the
top bar says so.

If you have no models yet, press **Finish without a library**. A library can be
added at any time: see [Libraries](libraries.md).

## Stop, and continue later

Every step is saved when you leave it. If you close the browser, the wizard goes
on at the same step the next time you sign in.

**Cancel configuration** ends the wizard. The finished steps are kept, and the
other settings have their defaults. To open the wizard again, press **Open the
setup wizard** on **Admin / Settings**.

## Next

- Import your first downloads: see [Importing downloads](importing.md).
- Open models in your slicer with one click: see [Opening models in your
  slicer](slicer.md).
- Connect your [printers](printers.md), and your [filaments](filaments.md) in
  Spoolman.

---

Next page: [Importing downloads](importing.md)
