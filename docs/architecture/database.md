# The database

## Synopsis

The tool remembers its libraries in SQLite: two files in the app data, and no server of
their own. Most of the content can be read again from the disk or drawn again. What
users added cannot be made again, and the rules on this page protect it.

| Section | |
|---|---|
| [Two files](#two-files) | Why the pictures are apart, and how the files are kept in step |
| [Schema and what writes to it](#schema-and-what-writes-to-it) | The tables, and how an old database is brought up to date |
| [Writing](#writing) | How many can write without waiting for each other |
| [Reconcile](#reconcile) | How the database follows the disk |
| [Packs and folders moved by hand](#packs-and-folders-moved-by-hand) | How a move is told from a deletion |
| [Missing packs](#missing-packs) | What happens to a pack that is not on the share |
| [A move the tool makes carries its row with it](#a-move-the-tool-makes-carries-its-row-with-it) | The rule for every part that moves files |
| [What users added](#what-users-added) | Tags, marks and prints when packs merge, split or go |
| [Backups](#backups) | Daily backups, export, import and restore |
| [Appdata retention](#appdata-retention) | What the tool removes from its own folder |
| [Where the code is](#where-the-code-is) | The modules |

## Two files

`omnichest3d.db` holds the library. `thumbnails.db` holds only pictures that the tool
drew, and is many times larger. A backup of the library is therefore small, and the
pictures can be drawn again.

SQLite cannot delete a row in one file because of a row in the other. Two rules keep the
two files in step:

- **Whoever removes a model, a pack or a cover removes its picture too**, in the same
  transaction. SQLite gives a free number to the next model, and a picture that stayed
  would become the picture of that model. For the same reason, a drawing that ends late
  is saved only if its model still exists.
- **The two files carry the same id.** If a backup is put back beside newer pictures,
  the ids differ. The tool then drops each picture made after the backup, and draws it
  again. A missing picture costs time, and a wrong picture would stay unnoticed.

## Schema and what writes to it

| Tables | What they hold |
|---|---|
| `packs`, `models`, `pack_files` | The packs, the models in them, and every file with its checksums |
| `model_checks`, `thumbnail_failures`, `model_colours` | What the tool found out about a model |
| `tags`, `pack_tags`, `user_marks`, `pack_covers` | What people added to a pack or a model |
| `library_folders`, `library_imports`, `library_totals` | The libraries, their first reading and their statistics |
| `pack_moves`, `pack_move_packs`, `pack_move_folders` | The moves of packs to another library, their packs, and the category folders that a move empties |
| `print_jobs`, `print_job_objects`, `print_runs`, `printers` | Print files, what was on the plate, and what a printer did |
| `users`, `sessions`, `client_computers` | Accounts, logins and paired computers |
| `settings`, `meta` | Settings that were changed, and facts about the database itself |

**The schema has a number, and each start brings an older database up to date.** All
steps run in one transaction, so a stop in the middle leaves the old database as it was.
Each step can run twice without harm.

**A pack's folder is the source of truth, and three columns repeat the folder's path.**
The name, the category and the library of a pack are read from its path. The three are
columns because a page filters and sorts by them. No function sets a column without the
path, so the columns and the path cannot disagree.

**A conflict is an error, never ignored.** Two packs cannot have one path. If the
database refuses a new pack, the run reports it and keeps the download. A write that
failed without a word would be followed by the deletion of the only copy.

**A new column that points at another table gets an index.** Without the index, SQLite
reads the whole table for each deleted row, while everybody else waits to write. A test
looks for a missing index in all tables.

## Writing

SQLite lets one writer in at a time. A login, a favorite and a drawn thumbnail are all
writes, and they come from many places at once.

- **The database is in WAL mode**, so readers never wait for a writer. WAL mode needs a
  local disk for the app data.
- **No file is touched inside a transaction.** The tool first reads what it needs from
  the share, and only then opens the transaction. Otherwise a slow share would make
  every login wait.
- **A transaction takes its lock at the start.** SQLite waits for another writer only at
  the start. A transaction that starts by reading and writes later is refused at once.
- **Long work is cut into short transactions**, so that others get their turn.

## Reconcile

Files change without the tool: someone adds a picture, renames a folder, deletes a pack.
**Refresh library** and the monitoring of a library compare the disk with the database,
and change the database. The code calls this *reconcile*.

- **A reading never deletes a pack's row.** A folder that is not there is marked as
  missing. See [Missing packs](#missing-packs).
- **A reading changes only what differs.** The rows of a pack are compared with its
  files, and are never made anew. A model that stays keeps its marks, its printed status
  and its picture.
- **A changed file loses its picture and keeps the rest.** The tool draws the picture
  again. Only the size tells a change here.
- **A library that is not there is left alone**, and so is a folder that cannot be read.
  An empty mount point must never look like a library whose packs were all deleted.
- **A pack that the tool did not file is adopted.** The date of its folder becomes the
  date on which it was added, and a date in the future becomes the present.

**Several packs are read at once**, 16 unless Settings says otherwise. On a share, most
of the time is waiting. The reading runs in a process of its own, since many threads in
the server would make every page slow. One thread writes the results, in a fixed order,
so the result does not depend on the number.

**Read again**, on a pack's page, does the same for one pack. There is one difference:
the reading of one pack cannot see where a folder of that pack went, and keeps the rows
of the folder until the next reading of the library.

## Packs and folders moved by hand

A pack that was moved in a file manager is, to a simple comparison, one missing pack and
one new pack. The new pack would have no tags, no marks and no thumbnails. So the tool
looks for the old pack first.

| What was moved | It is recognized if |
|---|---|
| A pack, to any library | Its model files are the same, by path and size, and the old folder is gone |
| A pack that was also changed, inside one library | At least 80% of its model files are the same, by name and size |
| A folder out of a pack, or into another | Its model files are exactly the same, and the folder is gone from the old pack |
| A model inside its pack | One file of that name and size is missing, and another is new |

- **Only a single match counts.** If two folders fit, the tool takes no folder, and the
  report names both. A wrong guess would put one pack's marks on another.
- **Pictures and documents do not count.** The tool itself writes pictures into a pack,
  and people add them.
- **If the old folder is still there, the new folder is a copy**, and becomes a new
  pack.

## Missing packs

A pack whose folder is missing keeps its row. Admins see such a pack with a badge, and
other accounts do not see the pack at all. When the folder is back, the badge goes.

**Only an admin removes such a row**, with **Forget…**, after a list that shows what
goes with each pack. The tool refuses while a library holds a folder that no pack has,
because that folder may be the missing pack under another name. A refresh finds out.

## A move the tool makes carries its row with it

**Whatever moves a folder changes the row in the same operation.** Renaming, merging,
splitting, changing a category, moving to another library and moving folders up all follow
this rule. An operation
that moved only the folder would make the next reading find a missing pack and a new
pack, and everything that people did would be lost without an error.

`execution/library_moves.py` renames and moves folders for all of these except the move to
another library:

- **Within one disk, a move is a rename. Between two disks, a move is a copy** under a
  hidden name, which is renamed when the copy is complete. Then the old files go, each
  only if its copy has the same size and date.
- **A copy that a restart cut off is settled at the next start.** An incomplete copy is
  removed, and a complete copy takes its place.

`execution/move_packs.py` moves packs to another library, in the background and with a
check of every file. [Moving packs to another
library](libraries.md#moving-packs-to-another-library) has its rules.

To test a new mover: move packs with it on a copy of a library, and then reconcile. The
report must show nothing missing, nothing new and nothing moved.

## What users added

Some facts exist only because someone entered them: tags, favorites, the wishlist, a
printed status, a printer, a print technology, the way up of a model, the link between a
print and a model. `library_db/handover.py` moves these facts, and every mover uses that
module.

- **A model keeps its number wherever it goes**, and keeps all that was set on the
  model.
- **A pack that ends while its files live on hands its facts over**: to the merged pack,
  or to the pack that holds the same files.
- **A model that is deleted as a copy hands its facts to the file that stays**, where
  that file has no such fact of its own.
- **A pack made from several packs is hidden if one of those packs was hidden.** Merging
  must not show someone what an admin hid.
- **What a delete takes on purpose is shown before**, in its pop-up.

A test holds every kind of fact against every mover, so a new kind of fact cannot be
forgotten.

## Backups

**A backup is made once a day** at the hour in **Admin / Database**, and written with
SQLite's own `VACUUM INTO`, which gives a complete copy while others write. The backup
is written under a temporary name and renamed at the end. A server that was off at that
hour makes the backup when it is on again.

- **An unchanged database gets no new backup.** The tool compares what the database
  holds and not its bytes, and leaves out who is signed in.
- **Only daily backups are deleted by themselves.** A backup made by hand, before a
  restore or by an import stays until an admin deletes it. Several servers can share a
  folder: each database has an id, and counts only its own backups.
- **A failure is shown** in the top bar and by the helper, and so is a daily backup that
  did not happen for two days. A backup that fails in silence is worse than none.
- **A second backup can go to an external folder**, with its own number to keep. The two
  backups are made independently, so a failure of one does not stop the other.
- **A backup must fit** and leave enough room for the tool's work.

**Pictures are included only if a switch says so.** The library and the pictures are
then copied one after the other, so no job may run between the two copies.

**Export** sends the database as it is at this moment to the browser, without writing on
the server, for a disk that has no room for another backup. The keys for printers are
blanked in the exported file.

**Restore** changes the files only at a start, since a running server always has them
open:

1. The backup is checked, copied beside the database, and checked again, every page.
2. A backup of the present database is made, unless the database holds no account and no
   pack.
3. The tool restarts, and exchanges the files before it opens anything.
4. If the restored database does not open, the old files come back, and the page says
   why.

A stop in the middle is finished by the next start. Everyone is signed out, because a
backup also holds the logins of its day.

**Import** takes a backup from a computer, checks it the same way and opens the same
question.

**A new installation restores a backup before any account exists.** The first page offers
the restore beside the admin account, with the same checks and the same exchange of the
files. These addresses are open, since nobody can sign in yet, and refuse as soon as an
account exists. They grant no more than the first page grants: whoever opens the first page
of a new installation can become its admin.

- **An account and a restore never both happen.** While a backup is being restored, the
  first page creates no account. If an account was created a moment before, the restore
  stops, because the restore would delete that account without a backup.
- **The page that waits for the restart asks the login page** whether the server has started
  again. After a failed restore there is still no account, so the login page sends the
  question on to the first page, which gives the same answer and says why the restore failed.

**A backup names folders as the old installation had them**, and holds no API key of a
printer. So the first start after a restore looks at each library, each print folder and each
printer, and keeps a note of what is left to do in the restored database. The page *After the
restore* shows the note at each sign-in of an admin, until nothing is left or an admin closes
the page.

- **A library that is not there is set aside.** Its packs keep their records, and its path
  brings the library back, on this page or on the Libraries page. A folder at the old path
  that holds none of the library's packs counts as another folder. While the note is kept, a
  library that is at its old path again comes back at the next start. A library that
  `OMNICHEST_STL_OUT_PATH` names is not set aside, because the variable would bring the
  library back at once. The page says that the variable or the mapping has to change.
- **A folder without the library's packs is refused** as the new path. The next refresh would
  mark every pack of the library as missing, and take the files in the folder for new packs.
- **The new path is looked for** beside the old path, in the mapped folders and in the
  folders directly inside the mapped folders. Forty packs, spread over the whole library, are
  looked for in each folder. A folder that holds more than half of the forty is filled in,
  and an admin confirms the path. The search ends after five seconds, so that a slow share
  does not hold up the page.
- **A print folder's new path** rewrites the paths of its prints and the list of print folders
  in one transaction, so the prints keep their links. The Settings page does the same for a
  print folder that is not there.

**A Library only backup leaves thumbnails missing.** The tool can shrink the large pictures
that are already in the library, or draw every model again. On 498 models of a library with
686,000 models, a shrunk thumbnail and a drawn one differed by 1.6 of 255 per pixel on
average. For the whole library, shrinking was estimated at 4 hours and drawing at 24 days. A
large picture is a JPEG and has no transparency, so a shrunk thumbnail keeps the light-gray
background in the dark theme. The choice is kept for each library until all its large pictures
were looked at. A restart in the middle, or a library that is not there at first, therefore
does not turn shrinking into drawing.

## Appdata retention

At each start the tool tidies its own folder, and removes only what it recognizes as its
own work:

- the records of runs, except the newest 50 and a run that is not finished;
- what the tool remembered about downloads that are gone;
- temporary folders of a tool that was stopped, if the folders are on its own list. Two
  servers can share an unpacking folder, so a name alone is no proof;
- daily backups above the number to keep.

**No job starts if the disk of the database is nearly full.** The disk must have room to
write both files of the database once more, and at least 2 GB. A job that already runs
is not stopped.

## Where the code is

| Module | Holds |
|---|---|
| `library_db/connection.py`, `library_db/schema.py` | Opening the two files, and the steps from one schema to the next |
| `library_db/packs.py`, `library_db/images.py`, `library_db/search.py` | Packs and models, pictures, and the search |
| `library_db/handover.py` | What users added, when packs move or go |
| `execution/reconcile.py`, `execution/pack_scan.py`, `execution/read_ahead.py` | The comparison with the disk |
| `execution/moved_packs.py`, `execution/gone_packs.py` | Packs moved by hand, and missing packs |
| `execution/library_moves.py` | Renaming and moving a folder |
| `execution/move_packs.py` | Moving packs to another library |
| `database_copies.py`, `webui/daily_backup.py` | Backups |
| `database_export.py`, `database_uploads.py`, `database_restore.py` | Export, import and restore |
| `webui/routes_first_restore.py` | The restore on the first page |
| `after_restore.py`, `webui/routes_after_restore.py` | What a restore leaves to do, and the page that shows it |
| `appdata.py` | What is removed at a start |
