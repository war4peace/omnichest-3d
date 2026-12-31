# Libraries

## Synopsis

A library is a folder on a share, with a folder for each category and in it a folder for
each pack. The tool can have several libraries. A new library is read where it is, and
the tool then keeps up with what changes there.

| Section | |
|---|---|
| [Importing a library](#importing-a-library) | The first reading, from the press of a button to a library that is ready |
| [Paused, stopped and resumed](#paused-stopped-and-resumed) | What a restart finds |
| [Who may use a library](#who-may-use-a-library) | The lock that keeps two jobs out of one folder |
| [Keeping up with a library](#keeping-up-with-a-library) | Monitoring, scheduled looks and nightly checks |
| [Forgetting a library](#forgetting-a-library) | How a library leaves the database and not the disk |
| [The Categories page](#the-categories-page) | Renaming and merging categories |
| [Moving packs to another library](#moving-packs-to-another-library) | The copy, its check, and what a restart finds |
| [A library's statistics](#a-librarys-statistics) | Where the figures come from |
| [Where the code is](#where-the-code-is) | The modules |

## Importing a library

The pages call it *adding* a library, and the code calls it an *import*. **A library is
adopted in place**: nothing is moved or copied. **Refresh library** runs the same stages
again, over what changed.

| Stage | What it does |
|---|---|
| Packs | Finds the pack folders and gives each a row |
| Index | Reads every file once, for its checksums |
| Clean-up | Runs the clean-up steps that an admin chose, only when a library is added |
| Pack names | Applies the naming rules, if chosen, only when a library is added |
| Covers | Chooses a picture for each pack |
| Print files, clean-up checks, corrupted files, colors | Read, and change nothing |
| Thumbnails | Handed to a job of its own, which goes on after the import has ended |

**The folder is checked before the button can be pressed.** The check reads only names,
and warns if the folder looks like a category, or like models that nobody sorted. A
wrong path would otherwise be noticed after hours of reading.

**A library can be used as soon as its covers are chosen.** Until then only admins see
the library. What follows takes longest and changes nothing that a user would wait for.

**The choices are made before, not during.** Settings holds what happens to a new
library: naming rules, clean-up steps, thumbnails, monitoring. The settings are read
once, at the press, so a later change does not reach a library that is being added. The
wizard changes the settings for one library.

**Automatic clean-up has a limit.** A step that would delete more than a quarter of the
packs, or of the bytes, does nothing. A rule that does not fit the library is then more
likely than a library with a quarter of junk. Every change is written to a list before
it is made, with its reason, and the library's tab links to the list.

**A share that disappears is waited for.** An unmounted share looks like an empty
folder. The tool asks again and again whether the library is still there, and repeats a
stage that ran while the library was unavailable.

**Libraries wait in line.** Several libraries can be added at once, and the tool reads
one library at a time.

**Step by step** adds a library with a stop after the first stage. The page then shows
what was found, and an admin says if it is the right folder. The stop waits for that
answer and is not a pause, so neither a restart nor another button goes past the
question.

**Prepare and Run wait for the index.** A download compared with half of an index would
be called new although the library has it.

## Paused, stopped and resumed

An import can take days, and the server may restart in the meantime. The database keeps
the stage and its counts, and every stage can run again and does only what is missing.

- **A pause is a decision, and a restart is not.** An import that was paused stays
  paused. An import that a restart cut off goes on by itself.
- **A failure waits for an admin.** A job that fails at a start would otherwise fail at
  each start.
- **A run is never started or resumed by itself**, since it deletes downloads. A run
  that was cut off is tidied up, as [From download to
  pack](pipeline.md#change-journal-and-stopped-runs) says.
- **Only the server resumes.** A command in a terminal does what it was asked.

**Long passes work below the pages.** The index, the thumbnails and the covers run at a
lower priority, so the pages stay quick. Work that a user waits for keeps its priority.

## Who may use a library

Two jobs must not work in the same folder: a reading could meet a pack that another job
is moving. `webui/library_lock.py` lets a job hold one library, or all of them. Renaming
a pack in one library is possible while another is being read.

- **An import holds its library only for the stages that change something.** After the
  covers the import releases the library, because the later stages only read.
- **A refused button says who holds the library**, and stays gray while that is so.
- **A move to another library holds one pack**, and its libraries only for a moment. See
  [Moving packs to another library](#moving-packs-to-another-library).
- **What the tool does by itself gives way.** A look or a reading by the monitoring
  holds a library for one pack at a time. A press waits for that pack at most, and is
  never refused because of it. Afterward the look asks the database again for what the
  press changed.

## Keeping up with a library

The look after a start, the monitoring and the schedule run only in Docker. An install
from source has the **Refresh library** button.

**A look after each start.** What changed while the server was off can only be found by
looking. A look is a refresh without the clean-up checks.

**Monitoring.** Linux can tell a program about each change in a folder. The tool asks
Linux for such notices for every folder of a library, and reads a pack one minute after
its last change.

- **The look asks for the notices of a folder before it lists the folder.** So no change
  falls between the listing and the first notice.
- **A pack that was moved is followed within seconds.** Nothing is read again, since its
  row only gets a new path.
- **A folder on another computer cannot be monitored.** Linux does not hear of changes
  made there. The page says so in place of the switch.
- **If notices were lost, the tool looks.** Linux keeps a limited number of notices.
  Linux says when notices were dropped, and the tool then reads the library as after a
  start.
- **A library that should be monitored and is not, is a warning** in the top bar after
  ten minutes, or as many as Settings says.

**A schedule.** Each library has an hour for a full look, weekly at first, and an hour
for its clean-up checks, every night at first. An hour that passed while the tool was
busy is taken late and not lost. The look is skipped if the monitoring had no gap since
the last look. The checks are skipped if the library did not change. A check deletes
nothing: what the checks find waits for an admin.

## Forgetting a library

**Forget this library…** removes everything about a library from the database, and
nothing from the disk. An admin needs the button after typing a wrong path, or before
sorting a share anew by hand.

- **The question shows what goes**: packs, models, tags, and whose marks.
- **The rows go in short steps** of about a tenth of a second, so that nobody waits. The
  size of each step follows from the time that the step before took.
- **The library's imports go first.** If the server stops in the middle, no import is
  left that would start again and bring the packs back.

## The Categories page

**A category is a name, and each library has a folder for it.** The page has a row for
each name and a column for each library. Two folders that differ only in capitals are
one category.

- **Renaming renames one folder in each library**, however many packs it holds.
- **Merging moves pack after pack.** If two packs have the same name, the pack that
  arrives gets its old category added, such as *Winged Knight (Ravenfell)*. The old
  category can stay on the packs as a tag.
- **`_UNSORTED` cannot be a target.** `_UNSORTED` means that nobody chose a category
  yet, so packs come there only by importing.
- **What cannot be written stays, and the rest goes ahead.** The question says so
  before.
- **What was hidden stays hidden** after a rename or a merge.
- **A folder that the tool has not read yet moves too**, and can be read at once.
- **Nothing else touches a library during a rename or a merge.** A job that reads a
  library keeps a category from being renamed, and the thumbnails wait for the renaming
  to end.
- **A restart does not continue the work.** What was in hand is written down first, and
  the next start only brings the rows and the folders into agreement.

## Moving packs to another library

**Move to library…** moves selected packs, or whole categories. Another library is often
on another disk, so a move is a copy of each pack and then a deletion. A pack can have
hundreds of gigabytes, so the packs move in the background. The deletion cannot be undone,
and every rule here protects the only other copy.

**One pack moves in five steps:**

1. **The copy** gets a hidden name in the other library, and no reading lists the copy.
   Each file is compared with its checksum in the database during the copy. If a file is
   damaged, the pack stays where it is.
2. **The copy is forced to the disk.** Until then the copy may exist only in the memory of
   the server.
3. **The old folder is listed again.** What changed during the copy is copied again.
4. **The exchange.** The copy gets the name of the pack, the row of the pack gets its new
   path, and the old folder gets a hidden name. A reading finds the pack exactly once,
   before the exchange or after it.
5. **The old folder is deleted**, each file only if the file is unchanged since the copy.

If both libraries are on one disk, a rename replaces the copy, and nothing is deleted.

- **Each step is written down before it begins.** The next start finishes an exchange that
  was cut off, or removes the incomplete copy. The move then continues by itself.
- **Only the pack in hand is locked.** A pack that has moved can be used at once, and a
  waiting pack can still be changed. The two libraries are held only during the exchange,
  so a refresh can run while packs move.
- **A pack is in no list from the press until the pack has moved.** Otherwise an admin could
  select the same pack for a second move.
- **The free space is checked before the move, and again after each pack.** The packs that
  are left must fit, and a reserve stays free. If the packs do not fit, the move pauses and
  waits for an admin. Two libraries on the same storage need room only for the largest
  pack, because the space of each pack comes back after its move.
- **Moves wait in line, and run one after another.** A move in line is checked as if the
  moves ahead had finished. Two copies at once would slow down both.
- **What the pop-up said is checked again at the press.** If something changed, the pop-up
  says so, and the admin presses again.
- **A folder that the tool has not read yet becomes a pack first.** The tool reads all such
  folders of a library before the first pack moves, because each reading goes through the
  whole library.
- **A category folder is removed when the last pack has left the folder**, and only if the
  folder is empty.
- **A pack in `_UNSORTED` moves only if the admin chooses a category for the move.** Packs
  come to `_UNSORTED` only by importing, so the pack cannot go to the `_UNSORTED` of the
  other library.

## A library's statistics

**The figures come from the database and not from the disk**, so a file added by hand
counts after the next reading. The figures are counted when the page is opened, and not
kept.

- **Each number that counts packs opens them** in the search, and uses the same rules as
  the search. The list is as long as the number says.
- **Growth is the difference between months.** The tool does not record when a file came
  or went. The tool saves the totals of each library once a day, and keeps the last
  totals of each month.
- **A repeated file has the same checksum as another file**, whatever its name. The page
  only counts repeated files. A step on the Clean-up page removes repeated files.
- **Charts are drawn on the server, each with a table beside it.** Nothing is told by a
  color alone.

## Where the code is

| Module | Holds |
|---|---|
| `library_folders.py` | The list of libraries, and whether each is there and can be written |
| `execution/library_import.py`, `execution/folder_check.py`, `execution/import_review.py` | The stages, the check before, and the review |
| `new_libraries.py`, `execution/cleaning.py`, `library_db/import_changes.py` | The choices for a new library, its clean-up, and the list of changes |
| `webui/library_line.py`, `execution/share_watch.py` | The line, and the wait for a share |
| `webui/resume.py` | What a start continues |
| `webui/library_lock.py`, `execution/giving_way.py` | Who may use a library |
| `execution/library_look.py`, `webui/library_hours.py`, `execution/night_checks.py` | Looks and the schedule |
| `inotify.py`, `execution/library_watch.py`, `webui/library_watching.py` | Monitoring |
| `execution/forget_library.py` | Forgetting a library |
| `execution/rename_category.py`, `execution/merge_categories.py`, `execution/new_folders.py` | Categories |
| `execution/plan_move.py`, `execution/category_moves.py`, `execution/move_room.py` | What a move to another library will do, and the free space |
| `execution/move_packs.py`, `webui/pack_mover.py` | The move of each pack, and the line of moves |
| `webui/move_popup.py`, `webui/routes_pack_moves.py` | The pop-up, and the page of a move |
| `library_db/statistics.py`, `webui/library_statistics.py`, `webui/charts.py` | Statistics |
