# Cleaning up a library

## Synopsis

What comes in through a run is already clean. A library that was filled by hand has
copies, leftovers of other programs, wrong names and archives that nobody unpacked. The
clean-up steps find all of these. Merging packs and moving folders out of a pack follow
the same rules, so this page covers them too.

| Section | |
|---|---|
| [A step looks, and then acts](#a-step-looks-and-then-acts) | The shape that all steps share |
| [Deleting](#deleting) | What every deletion in the tool does |
| [Archives inside the packs](#archives-inside-the-packs) | Copies, archives to unpack, and damaged archives |
| [Extensions and dates](#extensions-and-dates) | Files without an extension, wrong extensions, dates in the future |
| [Junk](#junk) | What counts, and how it is proved |
| [Duplicates](#duplicates) | Copies inside a pack, and packs that another pack holds |
| [Names and paths](#names-and-paths) | Paths that are too long, and names that Windows cannot open |
| [Merging several packs into one](#merging-several-packs-into-one) | Four downloads of one product |
| [Moving folders out of a pack](#moving-folders-out-of-a-pack) | One folder that holds a hundred packs |
| [Where the code is](#where-the-code-is) | The modules |

## A step looks, and then acts

**A look reads and changes nothing.** The result of a look is a small file in the app
data, and the page draws its list from that file. An admin sees every pack and every
file that would go, and presses a button above the list.

**An action does exactly what the list said, or nothing.** The page sends a checksum of
the list with the press. The tool makes the list again, and refuses if the two differ.
Each file is then compared once more with what the look saw, and a file that changed is
left alone.

**The order of the steps matters**, because each step changes what the next step finds.
Archives come first, since what comes out of them needs every other step. Names that
Windows cannot open come last, since a file that is junk needs no better name. A look
that is older than an earlier step's action is made again by itself.

**A stopped action can be pressed again.** The new press takes what is still on the
list.

**The rules for new downloads and for a library are the same code.** Otherwise a run
would bring in what the next clean-up removes.

## Deleting

Every deletion goes through `deletions.py`.

- **A deletion is written to the log before and after**, with the name of the user, and
  with each file by name. A server that stops in the middle still leaves an account of
  what went.
- **Gone means proved.** After a removal the tool asks the file system. If a folder is
  still there, its row stays, and the page says why. A question that fails is not an
  answer: a folder that the tool may not look at does not count as deleted.
- **The tool looks twice.** Unraid can hold one path on two disks and show only one of
  them. If the same file appears again after its deletion, the second copy goes too. A
  different file with that name stays.
- **A file that another program has open is left to that program.** The file system
  keeps such a file under a hidden name until the program closes the file. The tool does
  not count such a file as a failure, and removes the empty folder later.
- **An emptied folder goes too**, up to the pack's own.

## Archives inside the packs

| The archive | What happens |
|---|---|
| Everything in the archive is in the library | The archive is removed |
| The archive holds something that the library lacks | The archive is unpacked into its pack, and then removed |
| The archive cannot be opened, and the pack holds nothing else | The pack is removed |
| The archive needs a password, or is a part of a set | The archive is listed and never touched |

**The look compares checksums from the archive's own list. The action unpacks the
archive and compares the bytes.** A document or a picture that is only in the archive is
moved into the pack first. A program is not kept: nobody needs a program from a
stranger's archive.

**Only the same library counts.** A copy in another library is no reason to delete,
because an admin may forget that library one day.

## Extensions and dates

A file without an extension is no model to any program. The tool adds an extension only
if the content allows just one answer: the first bytes of a zip, or the exact length of
a binary STL.

A file dated in the future gets the newest date of the other files in its pack, and not
today's: a pack from long ago would otherwise appear as the newest. On some shares only
the account that a file belongs to can choose its date, and the file then gets today's.

The step also renames [files whose extension is wrong](thumbnails.md#mislabeled-files).

## Junk

**Each library chooses what is junk**: files that Windows, a Mac or other programs
leave, unfinished downloads, backups of Blender, material files that no model uses,
empty folders, web shortcuts.

**The name says what to look at, and the content says what goes.** A file called
`Thumbs.db` stays if its content is something else. What a Mac leaves often has the name
of a model: `_Arm.stl`, 4 KB long, is recognized by its first bytes.

**A pack without a model** can be deleted, listed or kept, as the library chooses. Such
a pack is deleted only if it holds nothing but pictures, documents, videos, programs and
junk. A pack with a print file is never on that list, because a slicer can still open
the file. Tags and marks do not save a pack without a model, but the page shows the tags
and marks before the pack goes.

**The tool asks for nothing twice**: the walk through a library during a refresh also
notes its empty folders and what a Mac left there.

## Duplicates

**A folder is a copy if the bytes of each of its files are somewhere in the other place
at least once.** One definition, in `execution/copies.py`, serves every part of the
tool. Names and places play no role. Junk and empty files prove nothing.

**Inside a pack**, whole folders are compared. What only looks like a copy was found by
trying the rules on whole libraries, and stays:

- the same `Base` folder in two versions of a model, since each version needs its own
  base;
- a left and a right part with the same content;
- a folder under 1 MB, or a folder without a model.

**Between packs** there are three kinds: two identical packs, a pack inside a bigger
pack, and a folder that another pack holds. The page proposes which side goes, and an
admin can choose the other side, or none.

- **The side to which users added something stays**: a printed status, a mark, a chosen
  cover. After that, a pack in a category wins over a pack in `_UNSORTED`, and the older
  pack over the newer. A pack on its own wins over its copy in a bundle.
- **What users added to the side that goes is handed over**, as [The
  database](database.md#what-users-added) says. If both sides have a different value,
  nothing can be handed over, and the side stays.
- **A pair never loses both sides.** The pairs are settled in order, and each pair knows
  which folders its proof rests on.
- **A pack that loses its last model goes whole**, and its pictures move to the pack
  that stays. A pack that someone put together from several others is left alone.
- **One press removes every copy.** Removing one copy can reveal another copy, so the
  look plays the rounds through in advance until no copy is left.

Before a copy is deleted, the tool proves again on the disk that the other copy is
there.

## Names and paths

**A path that is too long** cannot be opened by many Windows programs. A folder that
holds only one other folder, and at most pictures, is replaced by it. The rows move with
the files, so no thumbnail is drawn again. The folders of a figure for DAZ Studio or
Poser stay, because those programs look for fixed paths.

**A name that Windows cannot hold**, with a `:` or a dot at the end, is valid on the
server and unusable for a computer on the share. The step lists such names and replaces
what Windows refuses: `:` becomes `-`, and a dot or a space at the end goes.

## Merging several packs into one

Makers offer one product as several downloads: the parts, the supports, the pictures. An
admin selects the packs and names the new pack. Each old pack becomes a folder in the
new pack.

- **An admin selects the packs, and no rule does.** Names cannot tell four parts of one
  sculpture from a model by another artist.
- **The old packs stop being packs.** A pack is always two levels below its library.
- **Rows are moved to the new pack and never made anew**, so thumbnails, marks and
  printed statuses survive.
- **Three steps**: the selection, the plan, the work. The plan shows the final names and
  places. The work begins by making the plan again, since a page can stay open for
  hours.
- **All or nothing.** If one folder cannot be moved, all folders go back. A merge that a
  restart cut off is finished at the next start.
- **A merge stays in one library.** Between shares, a move would be a long copy.

There is no undo, but the folders can be moved out again.

## Moving folders out of a pack

Moving folders out is a merge backward: an admin selects folders at the top of a pack,
and each becomes a pack in a category.

- **Each folder is a case of its own.** A folder that cannot be moved stays, and the
  other folders go.
- **A folder whose name is taken in the category stays**, unless it is a copy of the
  pack that has the name. Such a copy is deleted, after the same proof as [a
  duplicate](#duplicates). The page shows beforehand which folders stay and which are
  deleted.
- **A pack left with nothing goes**, and its marks pass to the new packs.
- **The new packs are hidden if the old pack was hidden.**

## Where the code is

| Module | Holds |
|---|---|
| `webui/cleanup.py` | The steps, their order, and which look is out of date |
| `execution/look_records.py` | What a look found, and the checksum of a list |
| `deletions.py`, `locked_leftovers.py`, `access_problems.py` | Deleting, and what counts as gone |
| `execution/archives_in_packs.py`, `execution/archives_action.py` | Archives |
| `execution/lost_extensions.py`, `execution/future_dates.py` | Extensions and dates |
| `execution/junk.py`, `execution/macos_leftovers.py` | Junk, and what a Mac leaves |
| `execution/copies.py`, `execution/duplicates.py`, `execution/duplicate_pairs.py` | Duplicates |
| `execution/folder_compaction.py`, `execution/windows_names.py` | Paths and names |
| `execution/merge.py`, `execution/folder_moves.py` | Merging and moving out |
