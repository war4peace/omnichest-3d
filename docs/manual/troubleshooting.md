# Troubleshooting

Look in three places:

- **The top bar.** A warning triangle appears when something needs attention. Rest
  the pointer on the triangle to read what is wrong.
- **The task list**, beside the triangle. It shows the tasks that are running, and
  those that failed.
- **Admin / Logs.** Choose **WARNING and above** under **Level** to see only the
  problems.

If the web interface does not open at all, read the container's log: on Unraid,
click the container's icon and choose **Logs**. Elsewhere, type
`docker logs omnichest-3d`.

## The tool does not start

If the log says that a name `is not a setting this program reads`, correct the
name of the variable in the container's settings.

The first start after an update can take a few minutes, because the tool converts
the database. Open the container's log to see if this is the cause of the delay.
The log says `Updating the database for this version` when the conversion starts,
and `The database is updated` when the conversion is done.

## Warnings in the container's log

The tool starts despite these warnings, but you should resolve the issue.

| The log says | What to do |
|---|---|
| A folder `is not mapped` | Give the container that folder. Until you do, what the tool writes there is lost at the next update |
| `could not switch … to WAL journal mode` | The app data is on a network share. Move the app data to a disk in the same computer |

## Signing in

**The only admin has forgotten the password.** Set a new password from the
container's console: see [Accounts](accounts.md#the-only-admin-forgot-the-password).

## Libraries

| The problem | What to do |
|---|---|
| A folder is refused when you add it as a library | The page says why. Often the folder exists on the server, but the container was not given access to it: see [Installing](installing.md#change-a-folder-later) |
| Packs are on the disk but not in the list | Press **Refresh library** on the library's tab |
| Changes on the share are not noticed | Rest the pointer on the monitoring icon on the library's tab. A folder on another machine cannot be monitored, and a file copied straight to one of Unraid's disks is not noticed either. **Refresh library** finds all these changes |
| "Permission denied", or packs cannot be renamed or deleted | The user the tool runs as may not write to the folder. Correct the permissions of the share, or set `PUID` and `PGID` to the user who owns the files |
| A button is gray | Rest the pointer on the button to read why. Most often a task is using the same folders. Wait for the task to finish, or stop it in the task list |

## Imports

| The problem | What to do |
|---|---|
| A download is **Still downloading** or an **Incomplete download** | A part of the file is missing. Let the download finish, then press **Prepare** again. If the download has stopped, download the file again |
| **Not enough free space** | The disk for unpacking and the library's disk must each keep 54 GB free after the download is unpacked. **Prepare** says which of the two is short of space. Free some space there. For unpacking, you can also choose another disk for **Unpacking** |
| A large archive fails after a long time | The disk may be too slow. Raise `OMNICHEST_EXTRACTION_TIMEOUT_SECONDS`: see [Settings](settings.md) |

Other reasons why a download was not imported are on the page [Importing
downloads](importing.md).

## Thumbnails and the 3D view

**A model has no thumbnail.** On the library's tab under **Admin / Libraries**,
open **see which, and why** below **Thumbnails**. The usual reasons are:

- The model has not been drawn yet. The library's tab says how many are left.
- The file is damaged. Download the pack again.
- The model needs more memory than a model may use. Press **Start thumbnails** when
  more memory is free, or raise **Maximum rendering RAM usage** in
  [Settings](settings.md).
- The tool cannot read the format. For some formats, such as `.skp`, `.max` and
  `.lys`, the tool shows the picture saved in the file, and some files have no
  picture. See [Model formats](model-formats.md).

**The 3D view does not open a model.** You can still download the file. The usual
reasons are:

- The model is too large for a browser.
- The server does not have enough free memory to convert the model. Try again when
  more memory is free, or raise **Maximum rendering RAM usage** in
  [Settings](settings.md).
- The format holds no model the tool can read. See [Model
  formats](model-formats.md).

## The helper

| The problem | What to do |
|---|---|
| There is no **Open…** button | No computer is paired with your account, or **This browser** on **Computers** is set to **No computer** |
| The menu says that the helper is not running | Start **OmniChest 3D helper** on your computer |
| The helper finds no folder for a library | Your computer must be able to open the share. Open the share once in your file manager, then choose the folder in the helper's menu |
| A slicer is missing | Add the slicer in the helper's menu |
| **Open…** lists no program for a sliced file | The table under [Open a sliced file](slicer.md#open-a-sliced-file) shows which program opens which format. For any other program, choose **Add a slicer…** in the helper's menu |
| The menu of a sliced file says that the helper cannot do this yet | The helper is older than version 0.2.3. Download the new helper on the **Computers** page |
| On a Mac, CHITUBOX starts without the file | macOS does not let CHITUBOX read the share. In the Mac's **System Settings**, open **Privacy & Security / Files & Folders / CHITUBOX** and switch on **Network Volumes** |
| On a Mac, UVtools shows the word *UVtools* instead of the file | macOS does not let UVtools read the share. In the Mac's **System Settings**, open **Privacy & Security / Files & Folders / UVtools** and switch on **Network Volumes** |
| There is no **Open** button beside a document | No computer is paired with your account, or **This browser** on **Computers** is set to **No computer** |
| No program opened a document | Your computer has no program for the document's format. Install a program for the format, or click the document's name to read the document in the browser |
| OrcaSlicer cannot process a `.gcode.3mf` file | Bambu Studio saved the file. Open the file in Bambu Studio |
| An `.x3d` model is far too large in UltiMaker Cura | UltiMaker Cura reads the sizes in an `.x3d` file as meters. If the model was made in millimeters, set the scale in UltiMaker Cura to 0.1% |

## Files named `.fuse_hidden…` or `.nfs…`

A file was deleted while a program still had it open. Such a file disappears by
itself when that program closes it. Do not delete the file(s).

## Report a problem

If none of this helps, report the problem on
[GitHub](https://github.com/war4peace/omnichest-3d/issues). Say what you did, what
you expected and what happened. Add the version of the tool, which every page shows
beside its title, and the lines from **Admin / Logs**. Remove
names and addresses you want to keep private. [Reporting
problems](../../CONTRIBUTING.md#report-a-problem) lists everything that helps.
