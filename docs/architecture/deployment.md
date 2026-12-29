# Deployment

## Synopsis

The tool runs as one process, with its pages, its jobs and its database in it. The tool
is meant for two places: a container on an Unraid server, and a Linux machine that
reaches the same shares over the network.

| Section | |
|---|---|
| [One process](#one-process) | Why pages and jobs share one, and what a restart does |
| [The Docker image](#the-docker-image) | How the image is built, and what its start script does |
| [The Unraid template](#the-unraid-template) | What Unraid's own rules demand of the template |
| [The folders](#the-folders) | What each folder holds, and which must be on a local disk |
| [Where libraries are](#where-libraries-are) | Several shares, shown as one collection |
| [Read-only libraries](#read-only-libraries) | What still works in a library that cannot be written |
| [Library permissions](#library-permissions) | The modes the tool sets, and what it does with an unreadable file |
| [Runtime constraints](#runtime-constraints) | Free space, and copies on a network share |
| [Settings](#settings) | From a variable to a value on the page |
| [Logging](#logging) | One log, its size, and the record of every deletion |
| [Dependencies](#dependencies) | Exact versions, and the check of what is installed |
| [Where the code is](#where-the-code-is) | The modules |

## One process

The web interface and the jobs run in one process. One process fits a single container,
and a job can tell the pages about its progress without a second program in between. Two
kinds of work leave the process. Models are read in worker processes, which the system
may kill for the memory they use. Archives are unpacked by the archive programs.

**Restart** in the web interface replaces the program in place, so the process keeps its
number and a service manager or a container sees no stop.

## The Docker image

The `Dockerfile` has four stages. `build` installs the exact versions of the
[dependencies](#dependencies), compiles the reader for FBX files and installs the tool.
`runtime` adds the system programs. `test` runs the unit tests on that runtime, so they
meet the image's own Python and programs. `image` adds the start script.

- **Debian, and one minor version of Python.** Several dependencies are difficult to
  build on Alpine. A new patch version of Python changes nothing in the pictures, so
  only the minor version is fixed.
- **Only `linux/amd64`**, since Unraid runs on nothing else.
- **The image is large, about 1 GB.** VTK, which draws the thumbnails, takes more than
  half of that. A small drawing program of our own was tried first, and drew visibly
  broken pictures.

The start script, `docker/entrypoint.sh`, does four things:

1. Checks that `PUID` and `PGID` are numbers, and runs the tool as that user.
2. Gives the tool's own folders to that user, and never touches a library, the download
   folder, a folder of print files or the external backups.
3. Names the folders for the database and the backups to the tool, but only if these
   folders are mapped. A folder that is not mapped is lost at the next update.
4. Passes a stop on to the tool, and reports the tool's end as a clean end.

A command typed in the container's console goes through the same script. Docker opens
the console as root, and without the script the command would look for the database in
the wrong folder and leave files that the tool cannot write.

## The Unraid template

`docker/unraid-template.xml` holds the folders, the port, the user and Spoolman's
address. All other settings are on the tool's own pages. Some values follow from
Unraid's own rules:

- **An optional folder has no default.** Unraid skips a path that has neither a value
  nor a default, and the start script then finds the folder not mapped.
- **The limit on threads is raised.** Unraid allows 2,048 to a container, and each
  worker that draws thumbnails starts about three for each processor core.
- **A published template follows the rules of Unraid's catalog.** The description is
  plain text, the icon and the pictures are on GitHub, and a starting value stands in the
  field's default. The template and its icon are published in the repository
  [unraid-templates](https://github.com/war4peace/unraid-templates).
- **Nothing depends on a slow stop.** Unraid gives a container 10 seconds to stop unless
  somebody changes that time. The tool can be safely interrupted, and carries on, or
  tidies up, at its next start.

## The folders

| Folder | Holds | May be a network share |
|---|---|---|
| Downloads | The archives to import | Yes |
| Unpacking | Files while they are worked on | Yes |
| Libraries | The packs | Yes |
| App data | The database, the pictures, the records of runs | No |

**App data must be on a local disk.** The database is SQLite in WAL mode, which shares
memory between its readers, and a network share does not support this reliably. On a
network share, the database would be damaged, and not only slow. The tool logs a warning
if the disk refuses this mode.

**The database and its backups can each have a folder of their own.** A backup folder
may be on a share, because a backup is one file that is written once. The backup is
written under a temporary name and without file locks, which some shares do not support.

**A database folder that was changed without its files stops the tool.** If the new
folder is empty and the old folder holds a database, the tool says so and stops. Without
this check, the tool would start as a new installation.

**The external backup folder is tested before every backup.** The folder must exist, lie
on another disk or share than the database, be separate from the tool's other folders,
and give back what is written into the folder. An unmounted share is an empty folder on
the system disk, which this test refuses to fill.

**In a container, a folder must be in a mapping.** The tool refuses to add a library in
the container itself, since the next update would delete such a library.

**The paths never change under the database.** The database stores whole paths. In a
container, the paths are the container's own, and any folder of the server can be mapped
to them.

## Where libraries are

A server can have several shares with models. Each of these shares is a library, and all
libraries are browsed as one collection. One module, `library_folders.py`, lists the
libraries.

- **A library is named by the variable or added on the Libraries page.** The tool uses
  the libraries from both places. A library that the variable no longer names is set
  aside, and its packs keep their data.
- **A pack belongs to the library whose path is the longest beginning of its own.**
- **A library can be absent.** A folder that lists nothing while the database holds
  packs in it is an unmounted share, not an emptied library. The packs of an absent
  library are hidden from viewers, marked for admins, and never counted as deleted.
- **A library's number is never used again**, because choices and pages refer to it.
- **Every job that reads or writes files works on one library at a time.** A test fails
  if a module starts to read *the* library's path instead.

A new pack goes to the default library, unless somebody chooses another library for the
pack. **Admin / Settings** names the default library, and the Libraries page holds
everything that belongs to one library.

## Read-only libraries

A library on a share that is mounted read-only can be browsed, searched and downloaded
from. Nobody declares a library read-only: the tool asks the file system each time.

- **The refusal comes before the click.** A page shows the reason in the place of the
  button. No action stops half-way because a library is read-only.
- **What changes only the database still works**: tags, marks, covers, and the way up of
  a model.
- **Thumbnails are drawn, and the pictures beside the models are owed.** The tool
  notices by itself when the library can be written again, and then writes the pictures.
- **No run starts while the default library cannot be written.** Every download would
  fail at its last step, or land in the empty folder of an unmounted share.

## Library permissions

**Everything the tool puts into a library can be read and written by everybody**: `0777`
for folders and `0666` for files. Unraid uses the same modes for its shares. A library
is opened from other computers under accounts that the tool cannot know, and only the
rights for *others* are sure to apply to those accounts. The tool sets the modes file by
file and not through the process's default, because that default would also open the app
data and its password hashes.

**What the tool did not create keeps its modes and its owner.** The tool never follows a
symbolic link to set modes, because an archive could bring a link to any file of the
server.

**What the tool cannot read is logged and not repaired.** The log names the path, what
the tool was doing, and the reason. For a refused permission, the log also names
Unraid's *New Permissions* tool.

**Unreadable means unknown, and never deleted.** Only the answer *there is no such file*
counts as missing. A folder that cannot be listed keeps everything the database holds
below it. Without this rule, one wrong permission would cost users their tags and marks.

**A name that is not valid UTF-8 is left out and logged.** Old programs write such
names, and neither the database nor a page can hold these names. A folder that contains
such a file is never deleted, because no page could have shown the file.

**A download that fails part-way fails visibly.** If a file inside a zip cannot be
opened, the zip is sent without it, and the log says so. If the file breaks off during
the download, the tool cuts the connection, because a zip that ends normally would look
complete.

## Runtime constraints

**Unraid refuses writes below a free space that is set for each share.** The tool counts
that space as used. Before unpacking, the tool checks the free space of the unpacking
folder and of the library, each for itself. The [free space
guard](pipeline.md#free-space-guard) has the details.

**Files are copied by reading and writing them.** Linux can ask a network share to copy
a file by itself, which is faster. But the file server then keeps the source open for
minutes, and the source's folder cannot be removed. So all copies go through
`copying.py`, which never lets the share copy by itself.

## Settings

Configuration comes from `OMNICHEST_*` variables, and an admin can change most of what
matters on **Admin / Settings**.

- **The page wins.** A variable is only the value that the page starts from. A value
  that was saved once stays in force, even if the variable changes later.
- **No restart is needed.** A setting is read from the database at the moment its work
  starts, also by a command in a terminal.
- **One list holds all settings.** Each setting has a key, a parser and a default, and
  the same parser reads the typed value and the stored value. A refused value is
  explained under its box, and nothing is saved.
- **The page holds only what concerns the whole tool.** The settings of one library are
  on that library's tab.

Three rules guard the variables themselves:

- **An unknown `OMNICHEST_*` name stops the tool**, which then names the variable that
  was probably meant. A misspelled name would otherwise have no effect and no message.
- **An empty variable counts as not set**, because Unraid passes an empty field that
  way.
- **The downloads and the unpacking folder have no default.** The tool stops if either
  folder is not set. A run deletes filed downloads, so the tool never guesses where the
  downloads are.

## Logging

All parts of the tool, the web server among them, write to one log in one format.

- **The log file is limited to 10 MB and five older files.** The tool rotates the log
  file itself. A configured file replaces the output to the console, which nothing would
  limit. A container writes to the file and to the console, because Docker limits its
  own log.
- **The Logs page reads the files from the end**, so a long log costs no more than a
  short log. The page hides the routine requests at first, but the file holds these
  requests too. Only admins see the page, because a log names paths.
- **Every deletion is logged under one name**, `omnichest3d.deletions`: one line before
  the first file goes, one line for each file, and one line at the end. If the server
  stops in the middle, the log still says what was going on and who started it.

## Dependencies

**Every version is exact.** A new version of VTK changes every thumbnail in a library,
so no version changes by accident. `requirements.txt` holds the direct dependencies, and
`requirements.lock` holds all dependencies with the hashes of their files. The image
installs from `requirements.lock`, and pip refuses a file whose hash differs. A test
compares the lock with what is installed.

**Archives are unpacked by `7z`, `unrar` and `unzip`**, not by Python packages. These
programs come with the system, and most archives were made with the same programs.

**The checks are one script.** `scripts/check.sh` runs for a push, in the automatic
build and by hand, so the three cannot differ.

## Where the code is

| Module | Holds |
|---|---|
| `config.py` | The variables |
| `settings.py`, `webui/routes_admin_settings.py` | The settings and their page |
| `library_folders.py` | The libraries, and whether each is there and can be written |
| `library_permissions.py`, `access_problems.py` | The modes, and what cannot be read |
| `share_address.py` | Mounts, mappings and the network address of a share |
| `copying.py` | Every copy of a file |
| `deletions.py` | Every deletion, and its lines in the log |
| `logging_setup.py`, `webui/log_reader.py` | The log and its page |
| `Dockerfile`, `docker/`, `scripts/build-image.sh` | The image |
