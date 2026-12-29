# Archive intake

## Synopsis

A download folder is a pile: archives in several formats, archives cut into volumes,
loose models, pictures, and files that are still arriving. Before anything is unpacked,
the tool decides which files belong together, whether they are complete, and what the
pack will be called. **Prepare** shows the result, and a run follows it.

| Section | |
|---|---|
| [Intake units](#intake-units) | What counts as one download |
| [Is the download finished?](#is-the-download-finished) | How the tool knows without a clock |
| [Archive formats and volumes](#archive-formats-and-volumes) | How the volumes of one archive are found |
| [Sets their files deny](#sets-their-files-deny) | Why names alone never decide |
| [Volume sets the filename does not announce](#volume-sets-the-filename-does-not-announce) | Volumes whose names do not say that they are volumes |
| [The archive programs](#the-archive-programs) | How their answers are read |
| [Pictures and videos](#pictures-and-videos) | How a cover finds its download |
| [Naming](#naming) | From a file name to a pack's name |
| [Where the code is](#where-the-code-is) | The modules |

## Intake units

**Every download is unpacked into a folder of its own**, named after it, and nothing
else is ever put into that folder. No order and no number of downloads can then mix the
contents of two downloads.

A unit is one archive, one complete set of volumes, a group of loose models with the
same name, a folder, a folder together with an archive of the same name, or a file that
the tool cannot place. The whole folder is read before anything is grouped, because a
single volume does not tell which files belong to the set.

- **A file without an extension is known by its first bytes.** An archive or a model
  saved without its ending is still a download.
- **What a file manager leaves is passed over**, such as `.DS_Store` and `Thumbs.db`,
  but only if its content is what the name says.
- **A name that is not valid UTF-8 is read in the old character set of DOS** and the
  download is renamed. Prepare makes no other change in the download folder. Without the
  renaming, one unreadable name would stop every download.

A file that the tool cannot place stays where it is and is listed for an admin.

## Is the download finished?

**The content decides, and never the clock.** A download manager can hold a half-written
file for half an hour while other downloads continue. Any waiting time short enough to
be useful would call the half-written file finished. The tool reads the end that each
format defines:

| Format | Complete when |
|---|---|
| zip, 7z | The directory at the end of the file can be read |
| rar | `unrar` lists the archive without finding an early end, and each volume has its end mark |
| zip in volumes | All volumes that the last volume counts are there, and each volume is as long as its files need |
| STL | The reader that draws thumbnails can read the whole file |

A clock serves one purpose. A file that is not complete is watched for a few seconds,
and the page then says either *still downloading* or *incomplete download*. In both
cases the file stays where it is.

- **A missing program is not an incomplete download.** If `unrar` is not installed, only
  the archives that need `unrar` are held, and the page names the program.
- **An archive with a password is held for that reason.** The archive programs are
  always told not to ask for a password, because a program that asks would wait for an
  answer that nobody can give.
- **The working names of browsers are refused**, such as `.crdownload` and `.part`.

Some files have no mark at their end: folders, pictures, and models such as `.blend` or
`.fbx`. For such files the tool does not guess. **A run asks the admin to confirm that
all downloads have finished**, and the server refuses a run that was started without the
answer.

## Archive formats and volumes

Five ways of naming volumes are known:

| Names | What it is | Unpacked by |
|---|---|---|
| `name.part1.rar`, `name.part2.rar` | rar volumes | `unrar`, from the first |
| `name.rar`, `name.r00`, `name.r01` | Older rar volumes | `unrar`, from the `.rar` |
| `name.7z.001`, `name.7z.002` | A file cut into pieces | The program that the first bytes call for |
| `name.z01`, `name.z02`, `name.zip` | zip volumes. The `.zip` is the last | `7z` |
| `name--001.zip`, `name--002.zip` | A file cut into pieces | Joined first |

**One incomplete set is still unpacked**: a zip set whose final `.zip` is missing.
People delete exactly that file, and `7z` reads nearly everything without it. The pack
then lists what is missing. A gap anywhere else makes everything after it unreadable, so
the set waits.

## Sets their files deny

**A name proposes a set, and the files decide.** Two complete archives can be called
`Dragon.part1.rar` and `Dragon.part2.rar`. If the tool took the two archives for one
set, only the first archive would be unpacked, the program would report success, and
both archives would be deleted. So the tool checks each proposed set against the files
themselves:

- Each rar file says whether it is a volume, which number the volume has, and whether
  another volume follows.
- The last zip volume says how many volumes the set has.
- A file that can be read as a whole archive is not the first piece of a set.
- A file that runs over the end of one volume must go on at the start of the next
  volume. The check tells two sets apart that were saved under one name.

**No answer never counts as a no.** A volume that cannot be read yet leaves its set as
it is, and the tool checks later whether the volume is complete.

Two sets with the same names, sizes and dates can only be told apart by unpacking. If
the file across the boundary then fails, no pack is made, no volume is deleted, and the
next Prepare says that the volumes do not belong together.

## Volume sets the filename does not announce

Some volumes are named so that no rule finds them, such as `Pack_part1.rar`, or two
volumes with the same name, where the browser added ` (2)` to the second name. Each rar
volume says in its first bytes that it is a volume, and newer rar volumes also say their
number. The tool reads these bytes, uses the names only to see which volumes belong
together, and joins them if the numbers are complete and every boundary fits. An admin
can also put volumes together on the Importing page.

**A volume alone is never unpacked.** `unrar` would unpack a single volume without
complaint, and leave out everything that lies in the other volumes.

`unrar` finds the next volume by counting up a number in the name. If the names of the
volumes do not count up, the tool creates links with proper names in a temporary folder,
and renames nothing in the download folder. If anything in a joined set fails, nothing
is kept, because the join was more likely wrong than the archive.

## The archive programs

`unzip`, `unrar` and `7z` are started with a list of arguments and never through a
shell, so no file name can be read as a command. The three programs always run with
UTF-8 names, whatever the server's own language is. The input of the programs is closed,
so no program can wait for an answer.

- **Exit code 1 is a warning.** Sound archives often cause this warning. An exit code of
  2 or more is a failure.
- **For joined pieces a warning is a failure too**, because the tool joined the pieces
  itself.
- **rar is unpacked only by `unrar`.** `7z` from Debian lists a rar perfectly and cannot
  unpack a rar, so every check before the unpacking would pass.
- **A download that cannot be checked holds up only itself.**

## Pictures and videos

A picture or a video beside a download becomes the pack's cover. The tool matches the
picture to the download by name: first exactly, then after the naming rules, and then as
the download's name with a short addition. A match counts only if the picture fits
exactly one download. A file whose name does not say that it is a picture is only
suggested, and the page shows it with a box in which the match can be changed or taken
back. In the pack, the picture has the pack's name and the ending that fits its content.

## Naming

A chain of rules turns the name of a download into the name of a pack. The rules live in
one place, `naming.pack_key`, because three questions need the same answer: what the
folder is called, whether a picture belongs to a download, and whether two names mean
the same pack. Each change is written beside the name, so nobody has to guess what
happened.

| Rule | Example |
|---|---|
| Creator marks and advertising go, by a list that can be edited | `Dragon @creator` → `Dragon` |
| `_` and `+` become spaces, and so does a hyphen inside a word | `Sea-grub_destroyer` → `Sea grub destroyer` |
| An underscore between two digits becomes a hyphen | `Ironbeak 1_6` → `Ironbeak 1-6` |
| Time stamps, emoji and upload numbers go | `Vase_f85c8126fe` → `Vase` |
| `stl`, `zip`, `rar`, `.part1` and ` (2)` at the end go | `Knight STLs (1)` → `Knight` |
| A title that appears twice stays once | `Ice Dragon zip Ice Dragon` → `Ice Dragon` |
| A name in capitals only is written normally | `ROPE PUMPKIN V3` → `Rope Pumpkin V3` |
| What Windows cannot hold is replaced | `Who? Me` → `Who_ Me` |

- **One pass gives the final name.** What one rule removes can uncover work for an
  earlier rule, so the rules for the end of a name repeat until nothing changes. Running
  the chain on its own result changes nothing.
- **A spaced hyphen stays**, because it often stands between a maker and a title.
- **Capitals are changed only if the whole name is in capitals.** Capitals in one part
  are somebody's decision. A word with a digit or without a vowel keeps its capitals.
- **A name never becomes empty.** If the rules leave nothing, the original name is used.
- **A name that an admin types beats every rule.** The typed name only has to be valid
  on both Linux and Windows. A typed name that is already taken is kept and shown with a
  warning, because the admin chose that name.

**A pack in a library is never renamed unasked.** People type folder names into other
programs. New rules therefore apply to new downloads, and an admin applies them to a
library with **Rename packs…**, where each rule can be switched off and each renaming
can be taken back.

## Where the code is

| Module | Holds |
|---|---|
| `discovery/scanner.py`, `discovery/models.py` | Units, and the pictures beside them |
| `discovery/multipart.py`, `discovery/volume_sets.py` | The volumes' names, and what their files say |
| `discovery/rar_volume_header.py`, `discovery/rar_volume_chain.py` | What a rar volume says of itself |
| `planning/completeness.py` | Whether a download has arrived |
| `planning/dryrun.py` | Prepare |
| `planning/destination.py`, `planning/name_overrides.py` | The pack's folder, and names that were typed |
| `planning/download_names.py` | Names that are not valid UTF-8 |
| `naming/` | The rules, and the list of creator marks |
| `execution/archive_tools.py`, `execution/volume_links.py` | The archive programs, and links for `unrar` |
